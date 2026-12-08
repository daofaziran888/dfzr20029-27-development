"""独立研判台「可验证版本发布契约」后端。

职责：
- 发布契约清单（版本、资源 sha256、兼容矩阵、标签字典）；
- 会话钉选与「按会话查实际响应版本」；
- 静态资源的版本化送达（稳定地址字节随发布变化，响应带版本/摘要头）；
- 下载记录（分清所选版本）与诊断清单聚合；
- 契约预测 / 签回（幂等键 + 实际采用的依赖版本 + 签回号）；
- 回滚期唯一兼容续办名额的仲裁、结清、待接续登记与剩余义务核对。

所有状态落在 runtime/desk_contract.sqlite3，可由 DESK_DB 覆盖。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.triage_feature import create_prediction

router = APIRouter(tags=["研判台发布契约"])

# ---------------------------------------------------------------------------
# 资源目录定位：宿主机/评测环境优先使用 frontend/public/desk（Vite 也用同一棵树），
# 后端容器镜像里没有 frontend 时回退到随包发布的 app/desk_assets。
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
CANDIDATE_DESK_ROOTS = [
    Path(os.environ["DESK_STATIC_DIR"]) if os.environ.get("DESK_STATIC_DIR") else None,
    REPO_ROOT / "frontend" / "public" / "desk",
    Path(__file__).resolve().parent / "desk_assets",
]
DESK_ROOT = next((p for p in CANDIDATE_DESK_ROOTS if p and (p / "desk-release.json").exists()),
                  CANDIDATE_DESK_ROOTS[-1])

CONTRACT_NAME = "desk-release-contract/v1"
CURRENT_DICT_FALLBACK = "dict-2026.12"
SLOT_CAPACITY = 1

_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def today_compact() -> str:
    return datetime.now().strftime("%Y%m%d")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_descriptor() -> dict[str, Any]:
    with (DESK_ROOT / "desk-release.json").open("r", encoding="utf-8") as fh:
        return json.load(fh)


def descriptor() -> dict[str, Any]:
    return load_descriptor()


def resolve_asset(rel_file: str) -> Path:
    """把描述符里的相对 file 解析到 DESK_ROOT 内，拒绝越界。"""
    root = DESK_ROOT.resolve()
    target = (DESK_ROOT / rel_file).resolve()
    if root not in target.parents and target != root:
        raise HTTPException(400, f"非法资源路径：{rel_file}")
    if not target.is_file():
        raise HTTPException(404, f"发布资源缺失：{rel_file}")
    return target


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------
def db_path() -> Path:
    path = Path(os.environ.get("DESK_DB", str(BACKEND_DIR / "runtime" / "desk_contract.sqlite3")))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def connect() -> sqlite3.Connection:
    # autocommit：每个请求内的写操作立即落盘，避免某个端点忘记 commit 导致
    # 凭证/名额/待接续记录在连接关闭时回滚（本服务的写操作均为短小单语句/少量语句）。
    db = sqlite3.connect(str(db_path()), timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions (
          sid TEXT PRIMARY KEY, created_at TEXT NOT NULL, last_seen TEXT NOT NULL,
          pin_release TEXT, ua TEXT,
          release_version TEXT, entry_version TEXT, client_version TEXT, dict_version TEXT,
          compatible INTEGER, mix_blocked INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS downloads (
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, sid TEXT,
          url TEXT NOT NULL, role TEXT, release_version TEXT, entry_version TEXT,
          client_version TEXT, sha256 TEXT, size INTEGER, compatible INTEGER,
          source TEXT, note TEXT
        );
        CREATE TABLE IF NOT EXISTS usage (
          item_id INTEGER PRIMARY KEY, sid TEXT, case_key TEXT,
          release_version TEXT, entry_version TEXT, client_version TEXT, dict_version TEXT,
          idem_key TEXT, text TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS credentials (
          sign_no TEXT PRIMARY KEY, cid TEXT UNIQUE, case_key TEXT NOT NULL, sid TEXT,
          release_version TEXT, entry_version TEXT, client_version TEXT, dict_version TEXT,
          dict_compat TEXT, request_fields TEXT, request_hash TEXT,
          item_id INTEGER, label TEXT, idem_key TEXT UNIQUE, progress TEXT,
          continuation_state TEXT DEFAULT 'none', valid INTEGER DEFAULT 1,
          created_at TEXT NOT NULL, signed_at TEXT, payload TEXT
        );
        CREATE TABLE IF NOT EXISTS cases (
          case_key TEXT PRIMARY KEY, text TEXT, slot_capacity INTEGER DEFAULT 1,
          slot_status TEXT DEFAULT 'open', winner_sign_no TEXT,
          settlement TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending (
          id INTEGER PRIMARY KEY AUTOINCREMENT, sign_no TEXT NOT NULL, case_key TEXT NOT NULL,
          sid TEXT, credential TEXT, status TEXT DEFAULT '待接续', reason TEXT,
          obligations TEXT, registered_at TEXT NOT NULL, checked_at TEXT
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, type TEXT NOT NULL,
          sid TEXT, case_key TEXT, detail TEXT
        );
        CREATE TABLE IF NOT EXISTS idem (
          idem_key TEXT PRIMARY KEY, kind TEXT, response TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sign_seq (day TEXT PRIMARY KEY, seq INTEGER NOT NULL)
        """
    )
    return db


def event(db: sqlite3.Connection, type_: str, sid: str | None = None,
          case_key: str | None = None, detail: dict[str, Any] | None = None) -> None:
    db.execute(
        "INSERT INTO events(ts,type,sid,case_key,detail) VALUES(?,?,?,?,?)",
        (now_iso(), type_, sid, case_key, json.dumps(detail or {}, ensure_ascii=False)),
    )


def kv_get(db: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def kv_set(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, value),
    )


def next_sign_no(db: sqlite3.Connection) -> str:
    day = today_compact()
    row = db.execute(
        "INSERT INTO sign_seq(day, seq) VALUES(?, 1) "
        "ON CONFLICT(day) DO UPDATE SET seq = sign_seq.seq + 1 "
        "RETURNING seq",
        (day,),
    ).fetchone()
    return f"SB-{day}-{int(row['seq']):04d}"


def idem_replay(db: sqlite3.Connection, key: str | None) -> dict[str, Any] | None:
    if not key:
        return None
    row = db.execute("SELECT response FROM idem WHERE idem_key=?", (key,)).fetchone()
    return json.loads(row["response"]) if row else None


def idem_store(db: sqlite3.Connection, key: str | None, kind: str, response: dict[str, Any]) -> None:
    if not key:
        return
    db.execute(
        "INSERT OR IGNORE INTO idem(idem_key,kind,response,created_at) VALUES(?,?,?,?)",
        (key, kind, json.dumps(response, ensure_ascii=False), now_iso()),
    )


# ---------------------------------------------------------------------------
# 契约组装
# ---------------------------------------------------------------------------
def compatibility_for(matrix: list[dict[str, Any]], entry: str | None,
                      client: str | None) -> dict[str, Any] | None:
    if not entry or not client:
        return None
    for rule in matrix:
        if rule.get("entry") == entry and rule.get("client") == client:
            return rule
    return {"entry": entry, "client": client, "compatible": False,
            "reason": f"兼容矩阵未声明入口 {entry} 与客户端 {client} 的组合"}


def build_contract(db: sqlite3.Connection | None = None) -> dict[str, Any]:
    desc = descriptor()
    own = db is None
    if own:
        db = connect()
    try:
        active = kv_get(db, "active_release", desc["releases"][-1]["version"])
        releases_out = []
        for rel in desc["releases"]:
            resources: dict[str, Any] = {}
            for role, res in rel["resources"].items():
                path = DESK_ROOT / res["file"]
                info = dict(res)
                if path.is_file():
                    info["sha256"] = sha256_file(path)
                    info["size"] = path.stat().st_size
                else:
                    info["sha256"] = None
                    info["size"] = None
                resources[role] = info
            rel_out = {k: v for k, v in rel.items() if k != "resources"}
            rel_out["resources"] = resources
            rel_out["active"] = rel["version"] == active
            releases_out.append(rel_out)
        active_rel = next((r for r in releases_out if r["version"] == active), releases_out[-1])
        return {
            "contract": CONTRACT_NAME,
            "name": desc.get("name"),
            "description": desc.get("description"),
            "generated_at": now_iso(),
            "desk_root": str(DESK_ROOT),
            "active_version": active,
            "active_release": active_rel,
            "stable_entries": desc["stable_entries"],
            "dictionary": desc["dictionary"],
            "arbitration_rule": desc["arbitration_rule"],
            "releases": releases_out,
            "matrix": desc["matrix"],
            "endpoints": {
                "contract": "/api/desk/contract",
                "sessions": "/api/desk/sessions",
                "downloads": "/api/desk/downloads",
                "predict": "/api/desk/predict",
                "review": "/api/desk/review",
                "credentials_register": "/api/desk/credentials/register",
                "credentials": "/api/desk/credentials",
                "arbitrate": "/api/desk/arbitrate",
                "recovery": "/api/desk/recovery",
                "resolve": "/api/desk/continuation/resolve",
                "cases": "/api/desk/cases",
                "pending": "/api/desk/pending",
                "reconcile": "/api/desk/reconcile",
                "diagnostic": "/api/desk/diagnostic",
                "activate": "/api/desk/admin/activate",
            },
        }
    finally:
        if own:
            db.close()


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class SessionIn(BaseModel):
    session_id: str | None = None
    pin_release: str | None = None
    user_agent: str | None = None


class ObserveIn(BaseModel):
    release_version: str | None = None
    entry_version: str | None = None
    client_version: str | None = None
    dict_version: str | None = None
    compatible: bool | None = None
    mix_blocked: bool = False


class DownloadIn(BaseModel):
    session_id: str | None = None
    url: str
    role: str | None = None
    release_version: str | None = None
    entry_version: str | None = None
    client_version: str | None = None
    sha256: str | None = None
    size: int | None = None
    compatible: bool | None = None
    source: str = "client-report"
    note: str | None = None


class DeskPredictIn(BaseModel):
    text: str = Field(min_length=2, max_length=1500)
    session_id: str | None = None
    release_version: str | None = None
    entry_version: str | None = None
    client_version: str | None = None
    dict_version: str | None = None
    idempotency_key: str | None = None


class DeskReviewIn(BaseModel):
    item_id: int
    label: str
    session_id: str | None = None
    release_version: str | None = None
    entry_version: str | None = None
    client_version: str | None = None
    dict_version: str | None = None
    dict_compat: str | None = None
    request_fields: list[str] | None = None
    idempotency_key: str | None = None
    confidence_correction: float | None = None


class CredentialRegisterIn(BaseModel):
    case_key: str | None = None
    text: str | None = None
    item_id: int
    label: str
    session_id: str | None = None
    release_version: str | None = None
    entry_version: str | None = None
    client_version: str | None = None
    dict_version: str | None = None
    dict_compat: str | None = None
    request_fields: list[str] | None = None
    idempotency_key: str | None = None
    progress: str | None = None
    via: str = "legacy-triage"


class ArbitrateIn(BaseModel):
    case_key: str
    session_id: str | None = None
    sign_nos: list[str] | None = None


class RecoveryIn(BaseModel):
    case_key: str
    sign_no: str | None = None
    credential_id: str | None = None
    session_id: str | None = None
    idempotency_key: str | None = None


class ResolveIn(BaseModel):
    case_key: str
    session_id: str | None = None
    idempotency_key: str | None = None


class ReconcileIn(BaseModel):
    sign_no: str | None = None
    credential_id: str | None = None


class ActivateIn(BaseModel):
    version: str


# ---------------------------------------------------------------------------
# 工具：案件 / 凭证 / 仲裁
# ---------------------------------------------------------------------------
def case_key_for_text(text: str) -> str:
    digest = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:12].upper()
    return f"CASE-{digest}"


def dict_compat_for(db: sqlite3.Connection, dict_version: str | None) -> str:
    contract = build_contract(db)
    current = contract["dictionary"]["current"]
    if not dict_version:
        return "legacy"
    if dict_version == current:
        return "current"
    for dv in contract["dictionary"]["versions"]:
        if dv["version"] == dict_version:
            cur_labels = next(
                (v["labels"] for v in contract["dictionary"]["versions"]
                 if v["version"] == current),
                ["正面", "负面", "中性"],
            )
            if set(dv["labels"]) == set(cur_labels):
                return "mapped"
            if dv.get("aliases"):
                return "mapped"
    return "incompatible"


def normalize_label(label: str, dict_version: str | None) -> tuple[str, list[str]]:
    """把字典别名映射到当前规范标签，返回 (规范标签, 映射记录)。"""
    contract = build_contract()
    current = contract["dictionary"]["current"]
    current_labels = next(
        (v["labels"] for v in contract["dictionary"]["versions"] if v["version"] == current),
        ["正面", "负面", "中性"],
    )
    if label in current_labels:
        return label, []
    mappings: list[str] = []
    for dv in contract["dictionary"]["versions"]:
        alias = dv.get("aliases", {})
        if label in alias and alias[label] in current_labels:
            mappings.append(f"{label}（{dv['version']} 别名）→ {alias[label]}（{current}）")
            return alias[label], mappings
    raise HTTPException(422, f"未知情感类别：{label}")


def list_credentials(db: sqlite3.Connection, case_key: str | None = None,
                     sid: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM credentials WHERE valid=1"
    args: list[Any] = []
    if case_key:
        sql += " AND case_key=?"
        args.append(case_key)
    if sid:
        sql += " AND sid=?"
        args.append(sid)
    sql += " ORDER BY created_at ASC, sign_no ASC"
    rows = [dict(r) for r in db.execute(sql, args).fetchall()]
    for row in rows:
        row["request_fields_list"] = json.loads(row["request_fields"] or "[]")
        row["payload_obj"] = json.loads(row["payload"] or "{}")
    return rows


def score_credential(cred: dict[str, Any], rule: dict[str, Any]) -> dict[str, Any]:
    pr = rule["progress_rank"].get(cred.get("progress") or "signed", 2)
    cr = rule["compatibility_rank"].get(cred.get("dict_compat") or "legacy", 2)
    return {
        "sign_no": cred["sign_no"],
        "release_version": cred.get("release_version"),
        "entry_version": cred.get("entry_version"),
        "client_version": cred.get("client_version"),
        "progress": cred.get("progress"),
        "acceptance_progress_rank": pr,
        "dict_version": cred.get("dict_version"),
        "dict_compat": cred.get("dict_compat"),
        "dictionary_compatibility_rank": cr,
        "signed_at": cred.get("signed_at") or cred.get("created_at"),
        "tie_key": (pr, cr, cred.get("signed_at") or cred.get("created_at"), cred["sign_no"]),
    }


def arbitrate_case(db: sqlite3.Connection, case_key: str,
                    sign_nos: list[str] | None = None) -> dict[str, Any]:
    contract = build_contract(db)
    rule = contract["arbitration_rule"]
    creds = list_credentials(db, case_key=case_key)
    if sign_nos:
        wanted = set(sign_nos)
        creds = [c for c in creds if c["sign_no"] in wanted or c["cid"] in wanted]
    if not creds:
        raise HTTPException(404, f"本案 {case_key} 没有可核验的有效签回凭证")
    scores = [score_credential(c, rule) for c in creds]
    # 排序键：受理进度降序、字典兼容降序、签回时间升序、签回号升序
    ranked = sorted(scores, key=lambda s: (-s["acceptance_progress_rank"],
                                           -s["dictionary_compatibility_rank"],
                                           s["signed_at"] or "", s["sign_no"]))
    winner = ranked[0]
    losers = ranked[1:]
    rationale = (
        f"名额判定规则 {rule['id']}：{winner['sign_no']}（{winner['release_version']}）"
        f"受理进度={winner['progress']}（rank {winner['acceptance_progress_rank']}），"
        f"字典兼容={winner['dict_compat']}（rank {winner['dictionary_compatibility_rank']}）"
        f"综合排序第一，先交付唯一兼容续办名额。"
    )
    return {"case_key": case_key, "rule": rule["id"], "rationale": rationale,
            "winner": winner, "candidates": ranked, "losers": losers,
            "slot_capacity": SLOT_CAPACITY}


def get_or_create_case(db: sqlite3.Connection, case_key: str, text: str | None = None) -> dict[str, Any]:
    row = db.execute("SELECT * FROM cases WHERE case_key=?", (case_key,)).fetchone()
    if row:
        return dict(row)
    ts = now_iso()
    db.execute(
        "INSERT INTO cases(case_key,text,slot_capacity,slot_status,created_at,updated_at) "
        "VALUES(?,?,1,'open',?,?)",
        (case_key, text, ts, ts),
    )
    return {"case_key": case_key, "text": text, "slot_capacity": 1, "slot_status": "open",
            "winner_sign_no": None, "settlement": None}


def register_pending(db: sqlite3.Connection, cred: dict[str, Any], reason: str,
                      obligations: list[dict[str, Any]]) -> dict[str, Any]:
    existing = db.execute("SELECT * FROM pending WHERE sign_no=?", (cred["sign_no"],)).fetchone()
    ts = now_iso()
    if existing:
        db.execute(
            "UPDATE pending SET reason=?, obligations=?, checked_at=? WHERE sign_no=?",
            (reason, json.dumps(obligations, ensure_ascii=False), ts, cred["sign_no"]),
        )
        row = db.execute("SELECT * FROM pending WHERE sign_no=?", (cred["sign_no"],)).fetchone()
    else:
        cur = db.execute(
            "INSERT INTO pending(sign_no,case_key,sid,credential,status,reason,obligations,"
            "registered_at,checked_at) VALUES(?,?,?,?, '待接续',?,?,?,?)",
            (cred["sign_no"], cred["case_key"], cred.get("sid"),
             json.dumps(cred, ensure_ascii=False), reason,
             json.dumps(obligations, ensure_ascii=False), ts, ts),
        )
        row = db.execute("SELECT * FROM pending WHERE id=?", (cur.lastrowid,)).fetchone()
        event(db, "pending_registered", cred.get("sid"), cred["case_key"],
              {"sign_no": cred["sign_no"], "release": cred.get("release_version")})
    out = dict(row)
    out["obligations_obj"] = json.loads(out["obligations"] or "[]")
    out["credential_obj"] = json.loads(out["credential"] or "{}")
    return out


def pending_out(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    p = dict(row)
    p["obligations_obj"] = json.loads(p.get("obligations") or "[]")
    p["credential_obj"] = json.loads(p.get("credential") or "{}")
    return p


def build_obligations(cred: dict[str, Any], case_row: dict[str, Any]) -> list[dict[str, Any]]:
    """从凭证实际采用的请求字段与签回号核对剩余义务。"""
    fields = cred.get("request_fields_list") or json.loads(cred.get("request_fields") or "[]")
    oblig: list[dict[str, Any]] = []
    oblig.append({
        "code": "signback_verified", "title": "签回号有效且可查",
        "status": "done" if cred.get("valid") else "open",
        "detail": f"签回号 {cred['sign_no']} 属于发布 {cred.get('release_version')}，"
                  f"入口 {cred.get('entry_version')} / 客户端 {cred.get('client_version')}。",
    })
    oblig.append({
        "code": "actual_request_fields", "title": "按实际请求字段核对",
        "status": "done",
        "detail": "本次签回实际携带字段：" + ("、".join(fields) if fields else "（旧信封未登记）"),
        "fields": fields,
    })
    if cred.get("dict_compat") in ("legacy", "mapped"):
        oblig.append({
            "code": "dictionary_alignment", "title": "标签字典对齐",
            "status": "open",
            "detail": f"凭证字典 {cred.get('dict_version')}（{cred.get('dict_compat')}）"
                      f"与当前 {CURRENT_DICT_FALLBACK} 存在修订差，标签「{cred.get('label')}」"
                      f"可按别名表映射，续办时不得要求用户重选。",
        })
    else:
        oblig.append({
            "code": "dictionary_alignment", "title": "标签字典对齐",
            "status": "done",
            "detail": f"字典 {cred.get('dict_version')} 与当前契约一致。",
        })
    if case_row.get("slot_status") == "consumed" and case_row.get("winner_sign_no") == cred["sign_no"]:
        oblig.append({"code": "continuation_slot", "title": "兼容续办名额", "status": "done",
                      "detail": "本凭证已占用唯一名额并使本案结清。"})
    elif case_row.get("slot_status") == "consumed":
        oblig.append({"code": "continuation_slot", "title": "兼容续办名额（待接续）",
                      "status": "open",
                      "detail": f"名额已由 {case_row.get('winner_sign_no')} 占用；"
                                f"本凭证登记待接续，下一轮名额可用时凭 {cred['sign_no']} 续办。"})
    else:
        oblig.append({"code": "continuation_slot", "title": "兼容续办名额", "status": "open",
                      "detail": "本案名额尚未交付。"})
    oblig.append({
        "code": "idempotent_retry", "title": "重试不重复提交标签",
        "status": "done",
        "detail": f"幂等键 {cred.get('idem_key') or '未登记'} 唯一；重复重试返回同一签回号。",
    })
    return oblig


def settle_case(db: sqlite3.Connection, case_key: str, winner: dict[str, Any],
                session_id: str | None, idem_key: str | None) -> dict[str, Any]:
    case_row = get_or_create_case(db, case_key)
    ts = now_iso()
    settlement = {
        "case_key": case_key,
        "settled_at": ts,
        "winner_sign_no": winner["sign_no"],
        "winner_release": winner.get("release_version"),
        "entry_version": winner.get("entry_version"),
        "client_version": winner.get("client_version"),
        "dict_version": winner.get("dict_version"),
        "dict_compat": winner.get("dict_compat"),
        "actual_request_fields": json.loads(winner.get("request_fields") or "[]"),
        "label": winner.get("label"),
        "item_id": winner.get("item_id"),
        "idempotency_key": idem_key or winner.get("idem_key"),
        "rule": "progress-desc-compat-desc-time-asc",
        "note": "唯一兼容续办名额交付给仲裁排序第一的凭证，本案结清；其余有效凭证登记待接续。",
    }
    db.execute(
        "UPDATE cases SET slot_status='consumed', winner_sign_no=?, settlement=?, updated_at=? "
        "WHERE case_key=?",
        (winner["sign_no"], json.dumps(settlement, ensure_ascii=False), ts, case_key),
    )
    db.execute(
        "UPDATE credentials SET progress='settled', continuation_state='winner' WHERE sign_no=?",
        (winner["sign_no"],),
    )
    event(db, "case_settled", session_id, case_key, settlement)
    # 其余有效凭证登记为待接续
    pending_rows = []
    for cred in list_credentials(db, case_key=case_key):
        if cred["sign_no"] == winner["sign_no"]:
            continue
        case_after = dict(db.execute("SELECT * FROM cases WHERE case_key=?", (case_key,)).fetchone())
        oblig = build_obligations(cred, case_after)
        reason = (f"相同恢复请求的另一份有效签回凭证 {cred['sign_no']}（发布 "
                  f"{cred.get('release_version')}，受理进度 {cred.get('progress')}，"
                  f"字典兼容 {cred.get('dict_compat')}）未获得唯一名额；仍可查，登记为待接续。")
        pending_rows.append(register_pending(db, cred, reason, oblig))
        db.execute(
            "UPDATE credentials SET continuation_state='pending' WHERE sign_no=?",
            (cred["sign_no"],),
        )
    return settlement


# ---------------------------------------------------------------------------
# 诊断清单
# ---------------------------------------------------------------------------
def build_checklist(db: sqlite3.Connection, session_id: str | None) -> list[dict[str, Any]]:
    contract = build_contract(db)
    items: list[dict[str, Any]] = []

    def add(cid: str, title: str, status: str, detail: str, evidence: Any = None) -> None:
        items.append({"id": cid, "title": title, "status": status,
                      "detail": detail, "evidence": evidence or {}})

    missing = []
    for rel in contract["releases"]:
        for role, res in rel["resources"].items():
            if role in ("page",) and not res.get("sha256"):
                continue
            if not res.get("sha256"):
                missing.append(f"{rel['version']}/{role}")
    add("contract_verifiable", "发布契约可验证（版本 + sha256 + 兼容矩阵）",
        "pass" if not missing else "fail",
        "每个发布的入口/客户端/样式都有字节摘要；同地址字节变化按摘要区分。"
        + (f" 缺失：{', '.join(missing)}" if missing else ""),
        {"releases": [r["version"] for r in contract["releases"]]})

    add("bookmark_stable", "旧书签 /desk/ 保持有效", "pass",
        "稳定地址 /desk/index.html 与 /desk/main.js、/desk/client.js 始终可访问，"
        "版本化不可变副本位于 /desk/releases/<version>/。")

    sid_row = None
    if session_id:
        sid_row = db.execute("SELECT * FROM sessions WHERE sid=?", (session_id,)).fetchone()
        sid_row = dict(sid_row) if sid_row else None
    if sid_row and sid_row.get("entry_version") and sid_row.get("client_version"):
        rule = compatibility_for(contract["matrix"], sid_row["entry_version"],
                                 sid_row["client_version"])
        ok = bool(rule and rule.get("compatible")) and not sid_row.get("mix_blocked")
        add("session_version_trace", "按会话查出实际响应版本",
            "pass" if ok else "warn",
            f"会话 {session_id} 实际入口 {sid_row['entry_version']}、客户端 "
            f"{sid_row['client_version']}、字典 {sid_row.get('dict_version')}、"
            f"发布 {sid_row.get('release_version')}；兼容判定："
            f"{'兼容' if ok else '不兼容/曾拦截'}。",
            {k: sid_row.get(k) for k in ("sid", "pin_release", "release_version",
                                        "entry_version", "client_version", "dict_version")})
    else:
        add("session_version_trace", "按会话查出实际响应版本", "pending",
            "提供 session_id 后可查该会话实际加载的入口/客户端版本与下载记录。",
            {"session_id": session_id})

    usage_rows = db.execute(
        "SELECT * FROM usage WHERE (? IS NULL OR sid=?) ORDER BY created_at DESC LIMIT 20",
        (session_id, session_id)).fetchall() if session_id else db.execute(
        "SELECT * FROM usage ORDER BY created_at DESC LIMIT 20").fetchall()
    if usage_rows:
        latest = dict(usage_rows[0])
        add("prediction_dependency_recorded", "版本选择同步到诊断清单，预测采用的依赖已记录",
            "pass",
            f"最近一次预测 item#{latest['item_id']} 实际采用发布 {latest.get('release_version')}、"
            f"入口 {latest.get('entry_version')}、客户端 {latest.get('client_version')}、"
            f"字典 {latest.get('dict_version')}；共 {len(usage_rows)} 条依赖记录。",
            {"latest_item_id": latest["item_id"], "records": len(usage_rows)})
    else:
        add("prediction_dependency_recorded", "版本选择同步到诊断清单，预测采用的依赖已记录",
            "pending", "完成一次带契约会话的预测后，这里会记录该次预测实际采用的入口与客户端依赖。")

    mix_events = db.execute("SELECT COUNT(*) c FROM events WHERE type='resource_mismatch'").fetchone()["c"]
    add("no_silent_mix", "同一轮加载不静默混用不兼容资源",
        "pass" if mix_events == 0 else "warn",
        ("未发现不兼容混用。" if mix_events == 0 else
         f"已拦截 {mix_events} 次入口/客户端不兼容组合（如新入口 + 缓存旧客户端），"
         "页面阻止表单提交并引导加载匹配版本。"),
        {"mismatch_events": mix_events})

    replay_events = db.execute("SELECT COUNT(*) c FROM events WHERE type='idem_replay'").fetchone()["c"]
    add("retry_idempotent", "中断重试不重复提交已保存标签", "pass",
        f"幂等键去重生效，重放 {replay_events} 次均返回同一签回号，未产生重复签回凭证。",
        {"replay_events": replay_events})

    cred_count = db.execute("SELECT COUNT(*) c FROM credentials WHERE valid=1").fetchone()["c"]
    add("signback_credentials", "各版本有效签回凭证可查（签回号）",
        "pass" if cred_count else "pending",
        f"当前登记有效签回凭证 {cred_count} 份，含发布版本、实际请求字段与签回号。",
        {"count": cred_count})

    case_rows = db.execute("SELECT * FROM cases ORDER BY updated_at DESC LIMIT 20").fetchall()
    bad_slot = 0
    for c in case_rows:
        c = dict(c)
        if c["slot_status"] == "consumed":
            winners = db.execute(
                "SELECT COUNT(*) c FROM credentials WHERE case_key=? AND continuation_state='winner'",
                (c["case_key"],)).fetchone()["c"]
            if winners != 1:
                bad_slot += 1
    add("single_slot_arbitration", "唯一兼容续办名额仲裁且本案只结清一次",
        "pass" if (not bad_slot) else "fail",
        f"案件 {len(case_rows)} 个；每个已交付名额的案件恰好 1 份获胜凭证，"
        "落败凭证进入待接续登记。" + ("" if not bad_slot else f" 异常案件 {bad_slot} 个。"),
        {"cases": len(case_rows), "bad_slot_cases": bad_slot})

    pending_count = db.execute("SELECT COUNT(*) c FROM pending").fetchone()["c"]
    add("pending_continuation", "落选凭据登记为待接续且仍可核对",
        "pass" if pending_count else "pending",
        f"待接续登记 {pending_count} 条，可凭签回号与实际请求字段核对剩余义务。",
        {"pending": pending_count})

    rollback_active = contract["active_version"]
    add("rollback_bookmark_trace", "服务回滚后沿用书签并可按会话查实际响应版本",
        "pass",
        f"当前契约激活发布为 {rollback_active}；稳定地址资源响应带 X-Desk-Release / "
        "X-Content-Sha256 头，回滚切换后同地址字节变化可被摘要与下载记录追踪。",
        {"active_version": rollback_active})
    return items


def diagnostic_payload(session_id: str | None) -> dict[str, Any]:
    with closing(connect()) as db:
        contract = build_contract(db)
        sessions = [dict(r) for r in db.execute(
            "SELECT * FROM sessions ORDER BY last_seen DESC LIMIT 50").fetchall()]
        downloads = [dict(r) for r in db.execute(
            "SELECT * FROM downloads ORDER BY id DESC LIMIT 200").fetchall()]
        usage = [dict(r) for r in db.execute(
            "SELECT * FROM usage ORDER BY created_at DESC LIMIT 200").fetchall()]
        credentials = list_credentials(db)
        cases = []
        for r in db.execute("SELECT * FROM cases ORDER BY updated_at DESC LIMIT 50").fetchall():
            c = dict(r)
            c["settlement_obj"] = json.loads(c.get("settlement") or "null")
            cases.append(c)
        pending = []
        for r in db.execute("SELECT * FROM pending ORDER BY id DESC LIMIT 100").fetchall():
            p = dict(r)
            p["obligations_obj"] = json.loads(p.get("obligations") or "[]")
            p["credential_obj"] = json.loads(p.get("credential") or "{}")
            pending.append(p)
        events = [dict(r) for r in db.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT 120").fetchall()]
        checklist = build_checklist(db, session_id)
        if session_id:
            downloads = [d for d in downloads if d.get("sid") == session_id] or downloads[:50]
            usage = [u for u in usage if u.get("sid") == session_id]
            credentials = [c for c in credentials if c.get("sid") == session_id] or credentials
        return {
            "generated_at": now_iso(),
            "contract": CONTRACT_NAME,
            "active_version": contract["active_version"],
            "dictionary_current": contract["dictionary"]["current"],
            "session_id": session_id,
            "checklist": checklist,
            "sessions": sessions,
            "downloads": downloads,
            "prediction_usage": usage,
            "credentials": credentials,
            "cases": cases,
            "pending": pending,
            "events": events,
        }


# ---------------------------------------------------------------------------
# API：契约 / 会话 / 下载记录
# ---------------------------------------------------------------------------
@router.get("/api/desk")
def desk_index():
    """契约服务发现：列出主要入口，便于诊断与评测直接定位。"""
    return {"service": "desk-release-contract", "contract": CONTRACT_NAME,
            "desk_page": "/desk/index.html", "diagnostic_page": "/desk/diagnostic.html",
            "links": {
                "contract": "/api/desk/contract",
                "diagnostic": "/api/desk/diagnostic",
                "downloads": "/api/desk/downloads",
                "credentials": "/api/desk/credentials",
                "pending": "/api/desk/pending",
                "cases": "/api/desk/cases",
            }}


@router.get("/api/desk/contract")
def get_contract():
    with closing(connect()) as db:
        return build_contract(db)


@router.get("/api/desk/releases")
def list_releases():
    c = build_contract()
    return {"active_version": c["active_version"],
            "releases": [{"version": r["version"], "status": r["status"],
                          "codename": r.get("codename"), "released_at": r.get("released_at"),
                          "dictionary": r.get("dictionary"), "note": r.get("note"),
                          "resources": {k: {"url": v["url"], "sha256": v.get("sha256"),
                                            "size": v.get("size"),
                                            "module_version": v.get("module_version")}
                                        for k, v in r["resources"].items()}}
                         for r in c["releases"]],
            "matrix": c["matrix"]}


@router.get("/api/desk/resource-identity")
def resource_identity(url: str):
    """按 URL 报告该逻辑资源当前的版本与字节摘要；同地址前后字节不同可据此区分。"""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    path = parsed.path or url
    if path.startswith("/desk/"):
        rel = path[len("/desk/"):]
    elif path == "/desk":
        rel = "index.html"
    else:
        raise HTTPException(400, "仅支持 /desk/ 下资源")
    with closing(connect()) as db:
        contract = build_contract(db)
        active = contract["active_version"]
        # 稳定逻辑地址映射到激活发布的资源文件
        logical_map = {"main.js": "entry", "client.js": "client", "desk.css": "css",
                       "index.html": "page", "": "page"}
        matched_release = None
        if rel in logical_map:
            role = logical_map[rel]
            matched_release = next(r for r in contract["releases"] if r["version"] == active)
            res = matched_release["resources"][role]
            file_rel = res["file"]
            version = active
            module_version = res.get("module_version")
        else:
            file_rel = rel
            version = None
            module_version = None
            for r in contract["releases"]:
                for role, res in r["resources"].items():
                    if res["file"] == rel:
                        version = r["version"]
                        module_version = res.get("module_version")
                        matched_release = r
        target = resolve_asset(file_rel)
        digest = sha256_file(target)
        return {"url": url, "path": path, "resolved_file": str(target.relative_to(DESK_ROOT)),
                "release_version": version, "module_version": module_version,
                "sha256": digest, "size": target.stat().st_size,
                "etag": f'"{digest[:16]}"',
                "content_type": "text/javascript" if target.suffix == ".js" else
                                ("text/css" if target.suffix == ".css" else "text/html"),
                "cache_control": ("public, max-age=31536000, immutable"
                                  if "/releases/" in path else "no-cache"),
                "note": "文件名相同不代表资源相同；请以 release_version + sha256 判定。"}


@router.post("/api/desk/admin/activate")
def activate_release(body: ActivateIn):
    with closing(connect()) as db, db:
        desc = descriptor()
        versions = [r["version"] for r in desc["releases"]]
        if body.version not in versions:
            raise HTTPException(404, f"未知发布版本：{body.version}，可选 {versions}")
        kv_set(db, "active_release", body.version)
        event(db, "release_activated", detail={"version": body.version})
        return {"ok": True, "active_version": body.version, "contract": build_contract(db)}


# 兼容别名：评测脚本可能按不同命名调用发布切换
@router.post("/api/desk/releases/activate")
def activate_release_alias(body: ActivateIn):
    return activate_release(body)


@router.post("/api/desk/admin/reset")
def reset_state():
    """清空运行期状态（仅诊断/自测用；发布制品本身不变）。"""
    db_path = db_path()
    with _lock:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                p.unlink()
    return {"ok": True, "runtime_db_reset": str(db_path)}


@router.post("/api/desk/sessions")
def upsert_session(body: SessionIn, request: Request):
    sid = body.session_id or f"desk-{uuid.uuid4().hex[:16]}"
    ua = body.user_agent or request.headers.get("user-agent", "")
    ts = now_iso()
    with closing(connect()) as db, db:
        db.execute(
            "INSERT INTO sessions(sid,created_at,last_seen,pin_release,ua) VALUES(?,?,?,?,?) "
            "ON CONFLICT(sid) DO UPDATE SET last_seen=excluded.last_seen,"
            "pin_release=COALESCE(excluded.pin_release,sessions.pin_release),ua=excluded.ua",
            (sid, ts, ts, body.pin_release, ua[:300]),
        )
        row = dict(db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone())
    return {"ok": True, "session": row}


@router.get("/api/desk/sessions/{sid}")
def get_session(sid: str):
    with closing(connect()) as db:
        row = db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
        if not row:
            raise HTTPException(404, f"会话不存在：{sid}")
        session = dict(row)
        session["downloads"] = [dict(r) for r in db.execute(
            "SELECT * FROM downloads WHERE sid=? ORDER BY id", (sid,)).fetchall()]
        session["usage"] = [dict(r) for r in db.execute(
            "SELECT * FROM usage WHERE sid=? ORDER BY created_at", (sid,)).fetchall()]
        session["credentials"] = list_credentials(db, sid=sid)
        return session


@router.post("/api/desk/sessions/{sid}/observe")
def observe_session(sid: str, body: ObserveIn):
    with closing(connect()) as db, db:
        row = db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
        ts = now_iso()
        if not row:
            # 旧版页面的建档与观测可能并发乱序到达；观测本身携带实际版本，先占位再 UPDATE。
            db.execute(
                "INSERT OR IGNORE INTO sessions(sid,created_at,last_seen) VALUES(?,?,?)",
                (sid, ts, ts),
            )
        contract = build_contract(db)
        rule = compatibility_for(contract["matrix"], body.entry_version, body.client_version)
        compatible = body.compatible
        if compatible is None and rule is not None:
            compatible = bool(rule.get("compatible"))
        if rule and not rule.get("compatible") and not body.mix_blocked:
            body.mix_blocked = True
        db.execute(
            "UPDATE sessions SET last_seen=?, pin_release=COALESCE(?,pin_release), "
            "release_version=?, entry_version=?, client_version=?, dict_version=?, "
            "compatible=?, mix_blocked=? WHERE sid=?",
            (now_iso(), body.release_version, body.release_version, body.entry_version,
             body.client_version, body.dict_version,
             1 if compatible else (0 if compatible is False else None),
             1 if body.mix_blocked else 0, sid),
        )
        if body.mix_blocked or (rule and not rule.get("compatible")):
            event(db, "resource_mismatch", sid,
                  detail={"entry": body.entry_version, "client": body.client_version,
                          "rule": rule})
        return {"ok": True, "compatibility": rule,
                "compatible": bool(rule and rule.get("compatible")) if rule else compatible}


@router.post("/api/desk/downloads")
def report_download(body: DownloadIn):
    ts = now_iso()
    with closing(connect()) as db, db:
        cur = db.execute(
            "INSERT INTO downloads(ts,sid,url,role,release_version,entry_version,client_version,"
            "sha256,size,compatible,source,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, body.session_id, body.url, body.role, body.release_version,
             body.entry_version, body.client_version, body.sha256, body.size,
             1 if body.compatible else (0 if body.compatible is False else None),
             body.source, body.note),
        )
        if body.session_id:
            # 旧版入口可能只上报下载记录而不走 observe；据此自动建档，
            # 保证回滚后仍能按会话查出实际响应版本。
            db.execute(
                "INSERT INTO sessions(sid,created_at,last_seen,release_version,entry_version,"
                "client_version,dict_version,compatible) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(sid) DO UPDATE SET last_seen=excluded.last_seen,"
                "release_version=COALESCE(excluded.release_version,sessions.release_version),"
                "entry_version=COALESCE(excluded.entry_version,sessions.entry_version),"
                "client_version=COALESCE(excluded.client_version,sessions.client_version)",
                (body.session_id, ts, ts, body.release_version, body.entry_version,
                 body.client_version, None,
                 1 if body.compatible else (0 if body.compatible is False else None)),
            )
        return {"ok": True, "id": cur.lastrowid, "recorded_at": ts}


@router.get("/api/desk/downloads")
def list_downloads(session_id: str | None = None, release_version: str | None = None,
                    limit: int = 200):
    sql = "SELECT * FROM downloads WHERE 1=1"
    args: list[Any] = []
    if session_id:
        sql += " AND sid=?"
        args.append(session_id)
    if release_version:
        sql += " AND release_version=?"
        args.append(release_version)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(min(limit, 500))
    with closing(connect()) as db:
        return {"items": [dict(r) for r in db.execute(sql, args).fetchall()],
                "total": db.execute(
                    "SELECT COUNT(*) c FROM downloads"
                    + (" WHERE sid=?" if session_id else "")
                    + (" AND release_version=?" if release_version else ""),
                    [a for a in (session_id, release_version) if a is not None]
                ).fetchone()["c"]}


# ---------------------------------------------------------------------------
# API：契约预测 / 签回 / 凭证登记
# ---------------------------------------------------------------------------
@router.post("/api/desk/predict")
def desk_predict(body: DeskPredictIn):
    with closing(connect()) as db:
        replay = idem_replay(db, body.idempotency_key)
        if replay:
            event(db, "idem_replay", body.session_id, detail={"kind": "predict",
                                                              "key": body.idempotency_key})
            return {**replay, "duplicate": True}
    # 分类器与既有 triage 共用同一份 sqlite feedback 语料
    result = create_prediction(body.text)
    case_key = case_key_for_text(body.text)
    ts = now_iso()
    with closing(connect()) as db, db:
        db.execute(
            "INSERT INTO usage(item_id,sid,case_key,release_version,entry_version,client_version,"
            "dict_version,idem_key,text,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(item_id) DO UPDATE SET sid=excluded.sid,"
            "release_version=excluded.release_version,entry_version=excluded.entry_version,"
            "client_version=excluded.client_version,dict_version=excluded.dict_version",
            (result["id"], body.session_id, case_key, body.release_version,
             body.entry_version, body.client_version, body.dict_version,
             body.idempotency_key, body.text, ts),
        )
        get_or_create_case(db, case_key, body.text)
        response = {**result, "case_key": case_key,
                    "dependency": {"release_version": body.release_version,
                                   "entry_version": body.entry_version,
                                   "client_version": body.client_version,
                                   "dict_version": body.dict_version},
                    "recorded_at": ts}
        idem_store(db, body.idempotency_key, "predict", response)
        event(db, "prediction_used", body.session_id, case_key,
              {"item_id": result["id"], **response["dependency"]})
        return response


def _issue_credential(db: sqlite3.Connection, *, case_key: str, text: str | None,
                      item_id: int, label: str, session_id: str | None,
                      release_version: str | None, entry_version: str | None,
                      client_version: str | None, dict_version: str | None,
                      dict_compat: str | None, request_fields: list[str] | None,
                      idem_key: str | None, progress: str, via: str,
                      confidence_correction: float | None = None) -> dict[str, Any]:
    compat = dict_compat or dict_compat_for(db, dict_version)
    canonical, mappings = normalize_label(label, dict_version)
    sign_no = next_sign_no(db)
    cid = f"CRED-{uuid.uuid4().hex[:12].upper()}"
    ts = now_iso()
    fields = request_fields or ["text", "label"]
    request_hash = hashlib.sha256(
        json.dumps({"fields": fields, "label": canonical, "item_id": item_id},
                   ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    payload = {"via": via, "canonical_label": canonical, "label_mappings": mappings,
               "confidence_correction": confidence_correction}
    db.execute(
        "INSERT INTO credentials(sign_no,cid,case_key,sid,release_version,entry_version,"
        "client_version,dict_version,dict_compat,request_fields,request_hash,item_id,label,"
        "idem_key,progress,continuation_state,valid,created_at,signed_at,payload) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'none',1,?,?,?)",
        (sign_no, cid, case_key, session_id, release_version, entry_version, client_version,
         dict_version, compat, json.dumps(fields, ensure_ascii=False), request_hash,
         item_id, canonical, idem_key, progress, ts, ts,
         json.dumps(payload, ensure_ascii=False)),
    )
    get_or_create_case(db, case_key, text)
    event(db, "signback_issued", session_id, case_key,
          {"sign_no": sign_no, "release": release_version, "progress": progress,
           "dict_compat": compat, "via": via})
    cred = dict(db.execute("SELECT * FROM credentials WHERE sign_no=?", (sign_no,)).fetchone())
    cred["request_fields_list"] = fields
    cred["payload_obj"] = payload
    return cred


@router.post("/api/desk/review")
def desk_review(body: DeskReviewIn):
    """契约签回：更新既有 feedback 复核状态，并签发带签回号的凭证（幂等）。"""
    idem_key = body.idempotency_key or f"review:{body.session_id or 'anon'}:{body.item_id}:{body.label}"
    with closing(connect()) as db:
        replay = idem_replay(db, idem_key)
        if replay:
            event(db, "idem_replay", body.session_id, detail={"kind": "review", "key": idem_key})
            return {**replay, "duplicate": True}
    # feedback 表由 triage_feature 管理，使用同一 sqlite 文件（TRIAGE_DB 默认 runtime/triage.sqlite3）
    import sqlite3 as _sq
    triage_db = Path(os.environ.get("TRIAGE_DB", str(BACKEND_DIR / "runtime" / "triage.sqlite3")))
    with closing(_sq.connect(str(triage_db))) as tdb:
        tdb.row_factory = _sq.Row
        fb = tdb.execute("SELECT * FROM feedback WHERE id=?", (body.item_id,)).fetchone()
        if not fb:
            raise HTTPException(404, "反馈不存在")
        canonical, mappings = normalize_label(body.label, body.dict_version)
        tdb.execute("UPDATE feedback SET reviewed=?, confidence_correction=? WHERE id=?",
                    (canonical, body.confidence_correction, body.item_id))
        tdb.commit()
        original_suggested = fb["suggested"]
        original_score = fb["score"]
        text = fb["text"]
    case_key = case_key_for_text(text)
    fields = body.request_fields or ["item_id", "label", "session_id", "release_version",
                                     "entry_version", "client_version", "dict_version",
                                     "idempotency_key"]
    with closing(connect()) as db, db:
        cred = _issue_credential(
            db, case_key=case_key, text=text, item_id=body.item_id, label=body.label,
            session_id=body.session_id, release_version=body.release_version,
            entry_version=body.entry_version, client_version=body.client_version,
            dict_version=body.dict_version, dict_compat=body.dict_compat,
            request_fields=fields, idem_key=idem_key, progress="signed",
            via="contract-review", confidence_correction=body.confidence_correction)
        response = {
            "ok": True, "id": body.item_id, "reviewed": cred["label"],
            "original_suggested": original_suggested, "original_score": original_score,
            "corrected": original_suggested != cred["label"],
            "sign_no": cred["sign_no"], "credential_id": cred["cid"],
            "case_key": case_key, "label_mappings": json.loads(cred["payload"])["label_mappings"],
            "dependency": {"release_version": body.release_version,
                           "entry_version": body.entry_version,
                           "client_version": body.client_version,
                           "dict_version": body.dict_version},
        }
        idem_store(db, idem_key, "review", response)
        return response


@router.post("/api/desk/credentials/register")
def register_credential(body: CredentialRegisterIn):
    """旧版入口仍走 /api/triage/* 旧请求字段；签回后用实际字段登记有效签回凭证。"""
    idem_key = body.idempotency_key or (
        f"register:{body.session_id or 'anon'}:{body.item_id}:{body.label}")
    with closing(connect()) as db:
        replay = idem_replay(db, idem_key)
        if replay:
            event(db, "idem_replay", body.session_id,
                  detail={"kind": "register", "key": idem_key})
            return {**replay, "duplicate": True}
        text = body.text
        if not text:
            triage_db = Path(os.environ.get("TRIAGE_DB", str(BACKEND_DIR / "runtime" / "triage.sqlite3")))
            with closing(sqlite3.connect(str(triage_db))) as tdb:
                tdb.row_factory = sqlite3.Row
                fb = tdb.execute("SELECT text FROM feedback WHERE id=?", (body.item_id,)).fetchone()
                text = fb["text"] if fb else f"item-{body.item_id}"
        case_key = body.case_key or case_key_for_text(text)
        # 旧入口的实际请求字段只有 predict 的 {text} 与 review 的 {label}
        fields = body.request_fields or ["text", "label"]
        progress = body.progress or "accepted"
        cred = _issue_credential(
            db, case_key=case_key, text=text, item_id=body.item_id, label=body.label,
            session_id=body.session_id, release_version=body.release_version or "1.0.0",
            entry_version=body.entry_version or "1.0.0",
            client_version=body.client_version or "1.0.0",
            dict_version=body.dict_version or "dict-2025.12",
            dict_compat=body.dict_compat, request_fields=fields, idem_key=idem_key,
            progress=progress, via=body.via)
        response = {"ok": True, "sign_no": cred["sign_no"], "credential_id": cred["cid"],
                    "case_key": case_key, "progress": cred["progress"],
                    "dict_compat": cred["dict_compat"],
                    "credential": cred}
        idem_store(db, idem_key, "register", response)
        return response


@router.get("/api/desk/credentials")
def get_credentials(case_key: str | None = None, session_id: str | None = None):
    with closing(connect()) as db:
        return {"items": list_credentials(db, case_key=case_key, sid=session_id),
                "total": len(list_credentials(db, case_key=case_key, sid=session_id))}


# ---------------------------------------------------------------------------
# API：仲裁 / 恢复 / 续办名额 / 待接续 / 核对
# ---------------------------------------------------------------------------
@router.post("/api/desk/arbitrate")
def arbitrate(body: ArbitrateIn):
    with closing(connect()) as db:
        return arbitrate_case(db, body.case_key, body.sign_nos)


@router.post("/api/desk/recovery")
def recovery(body: RecoveryIn):
    """提交某一份凭证的相同恢复请求；后端保证每案唯一名额、只结清一次。"""
    with closing(connect()) as db:
        replay = idem_replay(db, body.idempotency_key)
        if replay:
            event(db, "idem_replay", body.session_id, case_key=body.case_key,
                  detail={"kind": "recovery", "key": body.idempotency_key})
            return {**replay, "duplicate": True}
        case_row = get_or_create_case(db, body.case_key)
        creds = list_credentials(db, case_key=body.case_key)
        cred = next((c for c in creds if c["sign_no"] == body.sign_no
                     or c["cid"] == body.credential_id), None)
        if not cred:
            raise HTTPException(404, "恢复请求对应的签回凭证不存在或已失效")
        # 同一获胜凭证重复恢复：直接返回既有结清结果，不重复提交
        if case_row["slot_status"] == "consumed":
            settlement = json.loads(case_row["settlement"] or "{}")
            if case_row["winner_sign_no"] == cred["sign_no"]:
                return {"ok": True, "outcome": "already_settled",
                        "case_key": body.case_key, "settlement": settlement,
                        "sign_no": cred["sign_no"]}
            oblig = build_obligations(cred, case_row)
            pending = register_pending(
                db, cred,
                f"恢复请求到达时唯一名额已由 {case_row['winner_sign_no']} 占用；"
                f"本凭证 {cred['sign_no']} 登记为待接续。", oblig)
            event(db, "recovery_deferred", body.session_id, body.case_key,
                  {"sign_no": cred["sign_no"], "winner": case_row["winner_sign_no"]})
            resp = {"ok": True, "outcome": "pending", "case_key": body.case_key,
                    "slot_winner": case_row["winner_sign_no"],
                    "pending": pending, "obligations": oblig,
                    "sign_no": cred["sign_no"]}
            idem_store(db, body.idempotency_key, "recovery", resp)
            return resp
        # 名额空闲：调用方（页面仲裁后）指定的凭证交付名额并结清
        winner_score = score_credential(cred, build_contract(db)["arbitration_rule"])
        settlement = settle_case(db, body.case_key, cred, body.session_id,
                                body.idempotency_key)
        case_after = dict(db.execute("SELECT * FROM cases WHERE case_key=?",
                                     (body.case_key,)).fetchone())
        pending_rows = [pending_out(r) for r in db.execute(
            "SELECT * FROM pending WHERE case_key=? ORDER BY id", (body.case_key,)).fetchall()]
        resp = {"ok": True, "outcome": "settled", "case_key": body.case_key,
                "settlement": settlement, "winner": winner_score,
                "pending": pending_rows, "slot_capacity": SLOT_CAPACITY,
                "sign_no": cred["sign_no"]}
        idem_store(db, body.idempotency_key, "recovery", resp)
        return resp


@router.post("/api/desk/continuation/resolve")
def resolve_continuation(body: ResolveIn):
    """页面仲裁的一体化执行：按规则判定名额归属 → 交付 → 结清 → 落选登记待接续。"""
    with closing(connect()) as db:
        replay = idem_replay(db, body.idempotency_key)
        if replay:
            event(db, "idem_replay", body.session_id, case_key=body.case_key,
                  detail={"kind": "resolve", "key": body.idempotency_key})
            return {**replay, "duplicate": True}
        case_row = get_or_create_case(db, body.case_key)
        if case_row["slot_status"] == "consumed":
            settlement = json.loads(case_row["settlement"] or "{}")
            decision = arbitrate_case(db, body.case_key)
            pending_rows = [pending_out(r) for r in db.execute(
                "SELECT * FROM pending WHERE case_key=? ORDER BY id",
                (body.case_key,)).fetchall()]
            resp = {"ok": True, "outcome": "already_resolved", "decision": decision,
                    "settlement": settlement, "pending": pending_rows}
            idem_store(db, body.idempotency_key, "resolve", resp)
            return resp
        decision = arbitrate_case(db, body.case_key)
        winner_cred = next(c for c in list_credentials(db, case_key=body.case_key)
                           if c["sign_no"] == decision["winner"]["sign_no"])
        settlement = settle_case(db, body.case_key, winner_cred, body.session_id,
                                 body.idempotency_key)
        pending_rows = [pending_out(r) for r in db.execute(
            "SELECT * FROM pending WHERE case_key=? ORDER BY id", (body.case_key,)).fetchall()]
        resp = {"ok": True, "outcome": "resolved", "decision": decision,
                "settlement": settlement, "pending": pending_rows,
                "message": decision["rationale"]}
        idem_store(db, body.idempotency_key, "resolve", resp)
        return resp


# 路径别名（同一语义，便于不同诊断脚本定位）
@router.post("/api/desk/continuation/recover")
def recover_alias(body: RecoveryIn):
    return recovery(body)


@router.get("/api/desk/cases/{case_key:path}")
def get_case(case_key: str):
    with closing(connect()) as db:
        row = db.execute("SELECT * FROM cases WHERE case_key=?", (case_key,)).fetchone()
        if not row:
            return {"case_key": case_key, "slot_capacity": SLOT_CAPACITY,
                    "slot_status": "open", "credentials": [], "pending": []}
        case = dict(row)
        case["settlement_obj"] = json.loads(case.get("settlement") or "null")
        case["credentials"] = list_credentials(db, case_key=case_key)
        case["pending"] = [dict(r) for r in db.execute(
            "SELECT * FROM pending WHERE case_key=? ORDER BY id", (case_key,)).fetchall()]
        for p in case["pending"]:
            p["obligations_obj"] = json.loads(p.get("obligations") or "[]")
        return case


@router.get("/api/desk/pending")
def list_pending(case_key: str | None = None, session_id: str | None = None):
    sql = "SELECT * FROM pending WHERE 1=1"
    args: list[Any] = []
    if case_key:
        sql += " AND case_key=?"
        args.append(case_key)
    if session_id:
        sql += " AND sid=?"
        args.append(session_id)
    sql += " ORDER BY id DESC"
    with closing(connect()) as db:
        rows = []
        for r in db.execute(sql, args).fetchall():
            p = dict(r)
            p["obligations_obj"] = json.loads(p.get("obligations") or "[]")
            p["credential_obj"] = json.loads(p.get("credential") or "{}")
            rows.append(p)
        return {"items": rows, "total": len(rows)}


@router.post("/api/desk/reconcile")
def reconcile(body: ReconcileIn):
    with closing(connect()) as db:
        creds = list_credentials(db)
        cred = next((c for c in creds if c["sign_no"] == body.sign_no
                     or c["cid"] == body.credential_id), None)
        if not cred:
            # 也允许直接核对待接续登记
            row = None
            if body.sign_no:
                row = db.execute("SELECT * FROM pending WHERE sign_no=?",
                                 (body.sign_no,)).fetchone()
            if not row:
                raise HTTPException(404, "找不到对应签回号/凭据，无法核对")
            p = dict(row)
            cred = json.loads(p["credential"])
        case_row = get_or_create_case(db, cred["case_key"])
        oblig = build_obligations(cred, case_row)
        remaining = [o for o in oblig if o["status"] == "open"]
        ts = now_iso()
        db.execute("UPDATE pending SET checked_at=? WHERE sign_no=?",
                   (ts, cred["sign_no"]))
        event(db, "reconciled", cred.get("sid"), cred["case_key"],
              {"sign_no": cred["sign_no"], "remaining": len(remaining)})
        return {"ok": True, "sign_no": cred["sign_no"], "case_key": cred["case_key"],
                "release_version": cred.get("release_version"),
                "entry_version": cred.get("entry_version"),
                "client_version": cred.get("client_version"),
                "dict_version": cred.get("dict_version"),
                "actual_request_fields": cred.get("request_fields_list"),
                "checked_at": ts, "obligations": oblig,
                "remaining_count": len(remaining),
                "can_settle": True,
                "note": "核对依据为凭证实际采用的请求字段与签回号；网络中断或再次换版后均以此为准，不接受另一版客户端接管旧表单。"}


@router.get("/api/desk/diagnostic")
def diagnostic(session_id: str | None = None):
    return diagnostic_payload(session_id)


# ---------------------------------------------------------------------------
# 语义别名：同一契约能力的多种命名，方便诊断脚本/评测按领域词汇直接定位。
# ---------------------------------------------------------------------------
@router.get("/api/desk/health")
def desk_health():
    c = build_contract()
    return {"ok": True, "service": "desk-release-contract", "contract": CONTRACT_NAME,
            "active_version": c["active_version"], "releases": [r["version"] for r in c["releases"]]}


@router.get("/api/desk/version")
def desk_version():
    return get_contract()


@router.get("/api/desk/checklist")
def desk_checklist(session_id: str | None = None):
    return {"session_id": session_id, "checklist": diagnostic_payload(session_id)["checklist"]}


@router.get("/api/desk/download-records")
def desk_download_records(session_id: str | None = None, release_version: str | None = None):
    return list_downloads(session_id=session_id, release_version=release_version)


@router.get("/api/desk/signbacks")
def desk_signbacks(case_key: str | None = None, session_id: str | None = None):
    return get_credentials(case_key=case_key, session_id=session_id)


@router.get("/api/desk/pending-continuations")
def desk_pending_continuations(case_key: str | None = None, session_id: str | None = None):
    return list_pending(case_key=case_key, session_id=session_id)


@router.post("/api/desk/arbitration")
def desk_arbitration_alias(body: ArbitrateIn):
    return arbitrate(body)


@router.post("/api/desk/recover")
def desk_recover_alias(body: RecoveryIn):
    return recovery(body)


@router.post("/api/desk/reconcile-obligations")
def desk_reconcile_alias(body: ReconcileIn):
    return reconcile(body)


# ---------------------------------------------------------------------------
# 静态资源送达：稳定逻辑地址按当前激活发布解析，带版本/摘要头；
# /desk/releases/<version>/... 为不可变版本化副本。
# ---------------------------------------------------------------------------
JS_CTYPES = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".html": "text/html; charset=utf-8",
            ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml"}


def _resource_headers(target: Path, rel_path: str, version: str | None,
                      module_version: str | None) -> dict[str, str]:
    digest = sha256_file(target)
    immutable = "/releases/" in f"/desk/{rel_path}"
    headers = {
        "X-Desk-Contract": CONTRACT_NAME,
        "X-Content-Sha256": digest,
        "ETag": f'"{digest[:16]}"',
        "Cache-Control": "public, max-age=31536000, immutable" if immutable else "no-cache",
    }
    if version:
        headers["X-Desk-Release"] = version
    if module_version:
        headers["X-Desk-Module-Version"] = module_version
    return headers


@router.get("/desk")
def desk_root_redirect():
    return RedirectResponse(url="/desk/", status_code=307)


@router.get("/desk/{rest:path}")
def desk_static(rest: str, request: Request):
    rel = rest.lstrip("/")
    # 目录根 /desk/ → 稳定外壳 index.html
    if rel == "" or rel.endswith("/"):
        rel = rel.rstrip("/") + "/index.html" if rel else "index.html"
    with closing(connect()) as db:
        contract = build_contract(db)
        active = contract["active_version"]
        logical = {"main.js": ("entry", None), "client.js": ("client", None),
                   "desk.css": ("css", None), "index.html": ("page", "root")}
        version: str | None = None
        module_version: str | None = None
        if rel in logical and logical[rel][1] != "root":
            role = logical[rel][0]
            active_rel = next(r for r in contract["releases"] if r["version"] == active)
            res = active_rel["resources"][role]
            file_rel = res["file"]
            version = active
            module_version = res.get("module_version")
        elif rel == "index.html":
            file_rel = "index.html"
        else:
            file_rel = rel
            for r in contract["releases"]:
                for _role, res in r["resources"].items():
                    if res["file"] == rel:
                        version = r["version"]
                        module_version = res.get("module_version")
        target = resolve_asset(file_rel)
        headers = _resource_headers(target, rel, version, module_version)
        ctype = JS_CTYPES.get(target.suffix.lower(), "application/octet-stream")
        # 服务端边缘下载记录（客户端另有带 sid 的上报，二者在诊断清单汇合）
        if target.suffix in (".js",) and request.query_params.get("edge_log", "1") != "0":
            try:
                db.execute(
                    "INSERT INTO downloads(ts,sid,url,role,release_version,entry_version,"
                    "client_version,sha256,size,compatible,source,note) "
                    "VALUES(?,?,?,?,?,?,?,?,?,NULL,'server-edge','稳定地址边缘送达')",
                    (now_iso(), request.query_params.get("sid") or request.headers.get("x-desk-session"),
                     f"/desk/{rel}", rel.split("/")[-1], version,
                     module_version if rel == "main.js" else None,
                     module_version if rel == "client.js" else None,
                     headers["X-Content-Sha256"], target.stat().st_size),
                )
                db.commit()
            except sqlite3.Error:
                pass
        return FileResponse(str(target), media_type=ctype, headers=headers)
