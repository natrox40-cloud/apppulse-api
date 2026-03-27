"""
AppPulse FastAPI Backend
========================
Endpoints:
  POST /apps                    - 앱 등록
  GET  /apps                    - 등록된 앱 목록
  GET  /apps/{app_id}/latest    - 최신 패널 데이터
  GET  /apps/{app_id}/report    - 최신 주간 리포트
  POST /apps/{app_id}/predict   - 예측 실행 + 리포트 생성
  POST /feedback                - 피드백 수집
  GET  /health                  - 서버 상태
 
배포: Vercel Serverless Functions 또는 Railway/Fly.io
"""
 
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
import os
import json
from datetime import datetime, date, timedelta
from supabase import create_client
 
app = FastAPI(title="AppPulse API", version="0.1.0")
 
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 프로덕션에서는 도메인 제한
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
 
# ---- Supabase ----
def get_db():
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise HTTPException(status_code=500, detail="Database not configured")
    return create_client(url, key)
 
 
# ---- Models ----
class AppRegister(BaseModel):
    app_id: str
    name: Optional[str] = None
    category: Optional[str] = None
    competitors: Optional[list[str]] = []
 
class FeedbackInput(BaseModel):
    report_id: int
    app_id: str
    feedback_type: str  # 'useful', 'inaccurate', 'action_taken'
    action_description: Optional[str] = None
 
class PredictRequest(BaseModel):
    generate_report: bool = True
    language: str = "ko"  # ko, en, ja, zh
 
 
# ---- Endpoints ----
 
@app.get("/health")
def health():
    return {"status": "ok", "timestamp": datetime.now().isoformat()}
 
 
@app.post("/apps")
def register_app(req: AppRegister):
    """앱을 모니터링 대상으로 등록합니다."""
    db = get_db()
    
    # config 테이블이 없으면 daily_panel에서 확인
    existing = db.table("daily_panel")\
        .select("app_id")\
        .eq("app_id", req.app_id)\
        .limit(1)\
        .execute()
    
    return {
        "app_id": req.app_id,
        "name": req.name or req.app_id,
        "status": "registered",
        "has_data": len(existing.data) > 0 if existing.data else False,
        "message": "앱이 등록되었습니다. 데이터 수집은 다음 자동 실행 시 시작됩니다." 
                   if not (existing.data and len(existing.data) > 0)
                   else "이미 데이터가 수집되고 있는 앱입니다."
    }
 
 
@app.get("/apps")
def list_apps():
    """등록된 앱 목록과 최신 상태를 반환합니다."""
    db = get_db()
    
    # daily_panel에서 앱별 최신 날짜 조회
    result = db.table("daily_panel")\
        .select("app_id, date, avg_rating_7d, negative_ratio_7d, health_score")\
        .order("date", desc=True)\
        .execute()
    
    if not result.data:
        return {"apps": []}
    
    # 앱별 최신 데이터만 추출
    seen = {}
    for row in result.data:
        aid = row["app_id"]
        if aid not in seen:
            seen[aid] = row
    
    apps = []
    for aid, row in seen.items():
        apps.append({
            "app_id": aid,
            "latest_date": row.get("date"),
            "rating_7d": row.get("avg_rating_7d"),
            "neg_ratio_7d": row.get("negative_ratio_7d"),
            "health_score": row.get("health_score"),
        })
    
    return {"apps": apps, "count": len(apps)}
 
 
@app.get("/apps/{app_id}/latest")
def get_latest_panel(app_id: str, days: int = 30):
    """앱의 최근 N일 패널 데이터를 반환합니다."""
    db = get_db()
    
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    result = db.table("daily_panel")\
        .select("*")\
        .eq("app_id", app_id)\
        .gte("date", cutoff)\
        .order("date", desc=False)\
        .execute()
    
    if not result.data:
        raise HTTPException(status_code=404, detail=f"No data found for {app_id}")
    
    return {
        "app_id": app_id,
        "days": len(result.data),
        "period": f"{result.data[0]['date']} ~ {result.data[-1]['date']}",
        "data": result.data,
    }
 
 
@app.get("/apps/{app_id}/report")
def get_latest_report(app_id: str):
    """앱의 최신 주간 리포트를 반환합니다."""
    db = get_db()
    
    result = db.table("weekly_reports")\
        .select("*")\
        .eq("app_id", app_id)\
        .order("report_date", desc=True)\
        .limit(1)\
        .execute()
    
    if not result.data:
        raise HTTPException(
            status_code=404, 
            detail=f"No report found for {app_id}. Run POST /apps/{app_id}/predict first."
        )
    
    report = result.data[0]
    
    # report_json이 문자열이면 파싱
    if isinstance(report.get("report_json"), str):
        try:
            report["report_json"] = json.loads(report["report_json"])
        except:
            pass
    
    return report
 
 
@app.get("/apps/{app_id}/reports")
def get_report_history(app_id: str, limit: int = 10):
    """앱의 리포트 이력을 반환합니다."""
    db = get_db()
    
    result = db.table("weekly_reports")\
        .select("id, app_id, report_date, drop_probability, rise_probability, risk_level, health_score")\
        .eq("app_id", app_id)\
        .order("report_date", desc=True)\
        .limit(limit)\
        .execute()
    
    return {"app_id": app_id, "reports": result.data or []}
 
 
@app.post("/apps/{app_id}/predict")
def run_prediction(app_id: str, req: PredictRequest = PredictRequest()):
    """앱의 예측을 실행하고 리포트를 생성합니다."""
    db = get_db()
    
    # 1. 최근 패널 데이터 가져오기
    panel_result = db.table("daily_panel")\
        .select("*")\
        .eq("app_id", app_id)\
        .order("date", desc=True)\
        .limit(90)\
        .execute()
    
    if not panel_result.data or len(panel_result.data) < 7:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient data for {app_id}. Need at least 7 days of panel data."
        )
    
    latest = panel_result.data[0]
    prev_week = panel_result.data[7] if len(panel_result.data) > 7 else panel_result.data[-1]
    
    # 2. 간이 예측 (전체 XGBoost 모델 대신 규칙 기반 임시 로직)
    # TODO: 나중에 학습된 XGBoost 모델을 로드하여 교체
    drop_prob = _simple_predict(latest, direction="drop")
    rise_prob = _simple_predict(latest, direction="rise")
    
    risk_level = "위험" if drop_prob >= 70 else "주의" if drop_prob >= 45 else "안전"
    
    # 3. 리포트 데이터 구성
    report_data = {
        "app_id": app_id,
        "report_date": latest["date"],
        "period_start": panel_result.data[min(6, len(panel_result.data)-1)]["date"],
        "period_end": latest["date"],
        "drop_probability": round(drop_prob, 1),
        "rise_probability": round(rise_prob, 1),
        "risk_level": risk_level,
        "health_score": latest.get("health_score"),
        "report_json": {
            "predictions": {
                "drop_probability": round(drop_prob, 1),
                "rise_probability": round(rise_prob, 1),
                "risk_level": risk_level,
            },
            "current_metrics": {
                "rating_7d": latest.get("avg_rating_7d"),
                "rating_3d": latest.get("avg_rating_3d"),
                "rating_14d": latest.get("avg_rating_14d"),
                "rating_30d": latest.get("avg_rating_30d"),
                "neg_ratio_7d": latest.get("negative_ratio_7d"),
                "review_count_7d": latest.get("review_count_7d"),
                "rating_accel_7v30": latest.get("rating_accel_7v30"),
                "negative_streak": latest.get("negative_streak"),
                "health_score": latest.get("health_score"),
                "health_std": latest.get("health_std"),
            },
            "prev_metrics": {
                "rating_7d": prev_week.get("avg_rating_7d"),
                "neg_ratio_7d": prev_week.get("negative_ratio_7d"),
            },
            "top_factors": _get_top_factors(latest, prev_week),
        }
    }
    
    # 4. LLM 브리핑 생성 (ANTHROPIC_API_KEY가 있는 경우)
    if req.generate_report and os.environ.get("ANTHROPIC_API_KEY"):
        try:
            briefing = _generate_briefing(report_data, language=req.language)
            report_data["briefing_text"] = briefing
        except Exception as e:
            report_data["briefing_text"] = f"브리핑 생성 실패: {str(e)}"
    
    # 5. Supabase에 저장
    save_data = {
        "app_id": app_id,
        "report_date": latest["date"],
        "period_start": report_data["period_start"],
        "period_end": report_data["period_end"],
        "drop_probability": report_data["drop_probability"],
        "rise_probability": report_data["rise_probability"],
        "risk_level": risk_level,
        "health_score": latest.get("health_score"),
        "briefing_text": report_data.get("briefing_text", ""),
        "report_json": json.dumps(report_data["report_json"], ensure_ascii=False, default=str),
    }
    
    db.table("weekly_reports").upsert(
        save_data, on_conflict="app_id,report_date"
    ).execute()
    
    return report_data
 
 
@app.post("/feedback")
def submit_feedback(req: FeedbackInput):
    """리포트에 대한 고객 피드백을 저장합니다."""
    db = get_db()
    
    result = db.table("feedback").insert({
        "report_id": req.report_id,
        "app_id": req.app_id,
        "feedback_type": req.feedback_type,
        "action_description": req.action_description,
    }).execute()
    
    return {
        "status": "saved",
        "feedback_type": req.feedback_type,
        "message": "피드백이 기록되었습니다. 향후 리포트 정확도 개선에 활용됩니다."
    }
 
 
# ---- Helper Functions ----
 
def _simple_predict(latest: dict, direction: str = "drop") -> float:
    """
    간이 예측 로직 (규칙 기반).
    TODO: 학습된 XGBoost 모델로 교체.
    """
    score = 30.0  # 기본 확률
    
    accel = latest.get("rating_accel_7v30") or 0
    neg_ratio = latest.get("negative_ratio_7d") or 0
    streak = latest.get("negative_streak") or 0
    volatility = latest.get("rating_volatility_7d") or 0
    momentum = latest.get("rating_momentum") or 0
    health = latest.get("health_score") or 0.5
    
    if direction == "drop":
        if accel < -0.1: score += 20
        elif accel < -0.05: score += 10
        elif accel > 0.05: score -= 10
        
        if neg_ratio > 0.3: score += 15
        elif neg_ratio > 0.2: score += 8
        elif neg_ratio < 0.1: score -= 10
        
        if streak >= 5: score += 15
        elif streak >= 3: score += 8
        
        if volatility > 0.5: score += 10
        
        if momentum < -0.1: score += 10
        elif momentum > 0.1: score -= 10
        
        if health < 0.4: score += 15
        elif health > 0.7: score -= 15
        
    else:  # rise
        if accel > 0.1: score += 20
        elif accel > 0.05: score += 10
        elif accel < -0.05: score -= 10
        
        if neg_ratio < 0.1: score += 15
        elif neg_ratio < 0.15: score += 8
        elif neg_ratio > 0.3: score -= 15
        
        if momentum > 0.1: score += 15
        elif momentum < -0.1: score -= 10
        
        if health > 0.7: score += 15
        elif health < 0.4: score -= 15
    
    return max(1.0, min(99.0, score))
 
 
def _get_top_factors(latest: dict, prev: dict) -> list:
    """패널 데이터에서 주요 변화 요인을 추출합니다."""
    factors = []
    
    checks = [
        ("rating_accel_7v30", "평점 변화 가속도", "추세"),
        ("negative_ratio_7d", "부정 리뷰 비율", "기본"),
        ("negative_streak", "부정 비율 연속 상승일", "기본"),
        ("rating_momentum", "평점 추세 방향", "추세"),
        ("rating_volatility_7d", "평점 변동성", "기본"),
        ("recovery_from_min", "최저점 대비 회복", "추세"),
        ("comp_rating_diff", "경쟁사 대비 격차", "기본"),
        ("days_since_version_change", "업데이트 경과일", "패치"),
    ]
    
    for col, name, tag in checks:
        curr = latest.get(col)
        prev_val = prev.get(col)
        if curr is not None:
            change = None
            if prev_val is not None and prev_val != 0:
                change = round(float(curr) - float(prev_val), 3)
            factors.append({
                "name": name,
                "category": tag,
                "current_value": round(float(curr), 3) if curr else None,
                "change": change,
            })
    
    return factors[:6]
 
 
def _generate_briefing(report_data: dict, language: str = "ko") -> str:
    """Claude API로 브리핑을 생성합니다. language: ko/en/ja/zh"""
    import anthropic
    
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return "API key not configured"
    
    client = anthropic.Anthropic(api_key=api_key)
    
    rd = report_data
    metrics = rd["report_json"]["current_metrics"]
    prev = rd["report_json"]["prev_metrics"]
    
    lang_instruction = {
        "ko": "전체를 한국어로 작성합니다.",
        "en": "Write the entire briefing in English.",
        "ja": "ブリーフィング全体を日本語で作成してください。",
        "zh": "请用中文撰写整份简报。",
    }
    
    prompt = f"""App '{rd['app_id']}' weekly analysis data. Write a briefing.
 
Predictions: Drop {rd['drop_probability']}%, Rise {rd['rise_probability']}%, Level {rd['risk_level']}
Current: 7d rating {metrics.get('rating_7d')}, 3d rating {metrics.get('rating_3d')}, 14d rating {metrics.get('rating_14d')}, 30d rating {metrics.get('rating_30d')}
Negative ratio: {metrics.get('neg_ratio_7d')}, Acceleration: {metrics.get('rating_accel_7v30')}, Negative streak: {metrics.get('negative_streak')} days
Health score: {metrics.get('health_score')} (uncertainty: {metrics.get('health_std')})
Last week: 7d rating {prev.get('rating_7d')}, negative ratio {prev.get('neg_ratio_7d')}
 
Minimum 2500 characters. Include: overall assessment, trend analysis, options to consider, disclaimer.
{lang_instruction.get(language, lang_instruction['ko'])}"""
 
    system = f"""You are an app market analysis expert. Write fact-based briefings.
Absolute rules: No technical terms (XGBoost, particle filter, Boltzmann, machine learning), no directive language (do this, we recommend), always mention both drop and rise probabilities.
Structure: Overall assessment → Trend analysis → Options to consider → Disclaimer.
{lang_instruction.get(language, lang_instruction['ko'])}"""
 
    response = client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=4000,
        system=system,
        messages=[{"role": "user", "content": prompt}]
    )
    
    return response.content[0].text
 
 
# ---- Run ----
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
 
