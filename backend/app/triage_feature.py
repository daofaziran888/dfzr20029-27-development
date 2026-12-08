"""TF-IDF 情感分类器：正面/负面/中性 + 低置信度转人工复核 + 反馈重训练。"""

from collections import Counter
from contextlib import closing
from math import log, sqrt
import os
from pathlib import Path
import re
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/triage", tags=["情感分类"])

# 情感分类样本库：涵盖不同行业的真实舆情表述
SAMPLES = {
    "正面": [
        "新产品发布后市场反响热烈，用户好评如潮",
        "公司财报显示同比增长，利润大幅提升",
        "客服响应速度获得消费者一致认可",
        "品牌形象持续提升，美誉度达到历史新高",
        "公益捐赠活动获得社会各界广泛赞誉",
        "技术创新成果荣获行业大奖，引领发展",
        "员工满意度调查结果优异，团队士气高涨",
        "合作伙伴点赞产品质量和服务水平",
        "产品质量通过国际权威认证，出口额增长",
        "粉丝社群活跃度持续攀升，口碑传播效应明显",
    ],
    "负面": [
        "用户投诉产品质量问题，退货率大幅增加",
        "数据泄露事件引发公众担忧和信任危机",
        "客服投诉激增处理缓慢用户强烈不满",
        "产品缺陷导致安全事故公司紧急召回",
        "高管不当言论引发网络声讨和抵制",
        "虚假宣传被监管部门调查处罚",
        "薪资拖欠引发员工集体维权行动",
        "环保违规被曝光企业形象严重受损",
        "供应链断裂导致交付延迟客户大规模流失",
        "涉及不正当竞争被同行起诉索赔",
    ],
    "中性": [
        "公司发布新产品技术白皮书供行业参考",
        "行业研究报告分析市场格局和发展趋势",
        "企业参加行业展会展示最新解决方案",
        "政策解读分析相关法规对企业的影响",
        "季度市场调研报告发布行业景气指数",
        "技术标准更新企业需调整合规策略",
        "行业论坛讨论数字化转型的实践案例",
        "宏观经济数据公布市场观望情绪浓厚",
        "企业发布可持续发展报告和ESG评级",
        "行业协会换届选举产生新一届理事会",
    ],
}


class SentimentInput(BaseModel):
    text: str = Field(min_length=2, max_length=1500, pattern=r"\S")


class SentimentReview(BaseModel):
    label: str
    confidence_correction: float | None = None


def connect():
    path = Path(os.environ.get("TRIAGE_DB", "runtime/triage.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS feedback ("
        "id INTEGER PRIMARY KEY, "
        "text TEXT NOT NULL, "
        "suggested TEXT, "
        "score REAL, "
        "example TEXT, "
        "reviewed TEXT, "
        "confidence_correction REAL)"
    )
    return db


def tokens(text):
    chunks = re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text.lower())
    return Counter(
        token
        for chunk in chunks
        for token in (
            [chunk]
            if chunk.isascii() or len(chunk) == 1
            else [chunk[i : i + 2] for i in range(len(chunk) - 1)]
        )
    )


def classify(text, examples):
    documents = [tokens(sample) for _, sample in examples]
    frequency = Counter(term for doc in documents for term in doc)

    def vector(counts):
        return {
            t: (1 + log(n)) * (1 + log((1 + len(documents)) / (1 + frequency[t])))
            for t, n in counts.items()
        }

    query = vector(tokens(text))
    query_norm = sqrt(sum(v * v for v in query.values()))
    scores = {}
    for (label, sample), doc in zip(examples, documents):
        vec = vector(doc)
        denom = query_norm * sqrt(sum(v * v for v in vec.values()))
        sim = sum(v * vec.get(t, 0) for t, v in query.items()) / denom if denom else 0
        if label not in scores or sim > scores[label][0]:
            scores[label] = (sim, sample)
    ranked = sorted(scores, key=lambda label: scores[label][0], reverse=True)
    best = ranked[0]
    score, sample = scores[best]
    runner_up = scores[ranked[1]][0] if len(ranked) > 1 else 0.0
    # 情感分类阈值：正面/负面区分度要求更高
    certain = score >= 0.15 and score - runner_up >= 0.04
    return (best if certain else None, round(score, 4), sample if score else None)


def detect_keywords(text, keyword_list):
    """关键词命中检测和加权评分"""
    hits = []
    total_weight = 0.0
    for kw in keyword_list:
        if kw.get("关键词", "") and kw["关键词"] in text:
            try:
                weight = float(kw.get("权重", 1))
            except (ValueError, TypeError):
                weight = 1.0
            hits.append({"keyword": kw["关键词"], "weight": weight, "category": kw.get("所属类别", "")})
            total_weight += weight
    return {"hits": hits, "total_weight": total_weight, "hit_count": len(hits)}


def check_alert_rules(sentiment, score, keyword_hits):
    """预警规则引擎：根据情感和关键词命中判定预警等级"""
    level = "无"
    reasons = []
    # 负面情感+高置信度 → 高级别预警
    if sentiment == "负面" and score >= 0.3:
        level = "高"
        reasons.append("负面情感高置信度")
    # 关键词命中权重高
    if keyword_hits.get("total_weight", 0) >= 2.0:
        if level == "无":
            level = "中"
        elif level == "中":
            level = "高"
        reasons.append(f"关键词命中权重{keyword_hits['total_weight']:.1f}")
    # 低置信度
    if score < 0.15:
        if level == "无":
            level = "低"
        reasons.append("低置信度需人工研判")
    return {"level": level, "reasons": reasons, "need_review": score < 0.15}


def create_prediction(text: str) -> dict:
    """执行一次预测并落库，返回预测结果（供 /api/triage/predict 与研判台契约接口复用）。"""
    text = text.strip()
    with closing(connect()) as db, db:
        base = [(k, s) for k, samples in SAMPLES.items() for s in samples]
        corpus = {sample: label for label, sample in base}
        for row in db.execute(
            "SELECT text,reviewed FROM feedback WHERE reviewed IS NOT NULL ORDER BY id"
        ):
            corpus[row["text"]] = row["reviewed"]
        sentiment, score, source = classify(text, [(k, s) for s, k in corpus.items()])
        cursor = db.execute(
            "INSERT INTO feedback(text,suggested,score,example) VALUES(?,?,?,?)",
            (text, sentiment, score, source),
        )
        return dict(
            id=cursor.lastrowid,
            text=text,
            suggested=sentiment,
            score=score,
            example=source,
            reviewed=None,
            confidence_correction=None,
        )


@router.post("/predict")
def predict(item: SentimentInput):
    text = item.text.strip()
    if len(text) < 2:
        raise HTTPException(422, "请至少输入两个字符")
    return create_prediction(text)


@router.post("/predict/batch")
def predict_batch(texts: list[str]):
    """批量情感分析"""
    results = []
    for text in texts:
        results.append(predict(SentimentInput(text=text)))
    return {"total": len(results), "results": results}


@router.get("/recent")
def recent():
    with closing(connect()) as db:
        items = [
            dict(r)
            for r in db.execute("SELECT * FROM feedback ORDER BY id DESC LIMIT 50")
        ]
        # 统计分布
        stats = {"正面": 0, "负面": 0, "中性": 0, "未确定": 0}
        for item in items:
            label = item.get("reviewed") or item.get("suggested") or "未确定"
            if label in stats:
                stats[label] += 1
            else:
                stats["未确定"] += 1
        return {
            "labels": list(SAMPLES),
            "items": items,
            "stats": stats,
            "model_version": "sentiment-v1.0",
        }


@router.post("/{item_id}/review")
def review(item_id: int, item: SentimentReview):
    if item.label not in SAMPLES:
        raise HTTPException(422, "未知情感类别")
    with closing(connect()) as db, db:
        row = db.execute("SELECT * FROM feedback WHERE id=?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(404, "反馈不存在")
        db.execute(
            "UPDATE feedback SET reviewed=?, confidence_correction=? WHERE id=?",
            (item.label, item.confidence_correction, item_id),
        )
        return dict(
            id=item_id,
            reviewed=item.label,
            original_suggested=row["suggested"],
            original_score=row["score"],
            corrected=(row["suggested"] != item.label),
        )


@router.get("/stats")
def triage_stats():
    """获取分类统计概览"""
    with closing(connect()) as db:
        total = db.execute("SELECT COUNT(*) as cnt FROM feedback").fetchone()["cnt"]
        reviewed = db.execute(
            "SELECT COUNT(*) as cnt FROM feedback WHERE reviewed IS NOT NULL"
        ).fetchone()["cnt"]
        low_confidence = db.execute(
            "SELECT COUNT(*) as cnt FROM feedback WHERE score < 0.15 AND suggested IS NOT NULL"
        ).fetchone()["cnt"]
        return {
            "total_predictions": total,
            "reviewed_count": reviewed,
            "low_confidence_count": low_confidence,
            "review_rate": round(reviewed / total * 100, 1) if total else 0,
            "classification_labels": list(SAMPLES.keys()),
        }