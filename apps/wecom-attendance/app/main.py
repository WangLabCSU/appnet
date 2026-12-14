"""企业微信打卡数据 API（公开只读，默认返回最近 30 天）。

对外地址：https://lisom.work/wecom-attendance
"""

from __future__ import annotations

import csv
import io
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from . import wecom

TZ = ZoneInfo("Asia/Shanghai")
ROOT_PATH = os.environ.get("WECOM_ROOT_PATH", "/wecom-attendance")
API_TOKEN = os.environ.get("WECOM_API_TOKEN", "")
SYNC_TIME = os.environ.get("WECOM_SYNC_TIME", "02:30")
SYNC_DAYS = int(os.environ.get("WECOM_SYNC_DAYS", "3"))
RATE_LIMIT = int(os.environ.get("WECOM_RATE_LIMIT", "120"))  # 每 IP 每分钟

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wecom-attendance")


# ---------------------------------------------------------------- 写操作鉴权


def require_token(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> None:
    if not API_TOKEN:
        raise HTTPException(503, "写操作未启用（未配置 WECOM_API_TOKEN）")
    supplied = token or x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if supplied != API_TOKEN:
        raise HTTPException(401, "invalid token")


# ---------------------------------------------------------------- 限流


_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_limited(ip: str) -> bool:
    now = time.time()
    with _hits_lock:
        bucket = [t for t in _hits.get(ip, []) if now - t < 60]
        if len(bucket) >= RATE_LIMIT:
            _hits[ip] = bucket
            return True
        bucket.append(now)
        _hits[ip] = bucket
        if len(_hits) > 10000:  # 防止字典无限增长
            for key in [k for k, v in _hits.items() if not v or now - v[-1] > 300]:
                _hits.pop(key, None)
    return False


# ---------------------------------------------------------------- 定时任务


def _next_run_at(now: datetime) -> datetime:
    hh, mm = (int(x) for x in SYNC_TIME.split(":"))
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


def _scheduler() -> None:
    """每天 SYNC_TIME 增量同步；启动时若超过 20 小时未同步则补一次。"""
    last = wecom.sync_status(1).get("last_success_at")
    if not last:
        try:
            log.info("首次启动，回溯 %s 天同步", wecom.BACKFILL_DAYS)
            log.info("同步结果: %s", wecom.sync())
        except Exception as exc:
            log.error("首次同步失败: %s", exc)
    else:
        try:
            last_dt = datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
            if datetime.now(TZ) - last_dt > timedelta(hours=20):
                log.info("距上次同步超过 20 小时，补一次")
                log.info("同步结果: %s", wecom.sync(days=SYNC_DAYS))
        except Exception as exc:
            log.error("启动补同步失败: %s", exc)

    while True:
        now = datetime.now(TZ)
        nxt = _next_run_at(now)
        wait = (nxt - now).total_seconds()
        log.info("下次同步计划: %s", nxt.strftime("%Y-%m-%d %H:%M:%S"))
        while wait > 0:
            time.sleep(min(wait, 300))
            wait -= 300
        try:
            log.info("开始每日增量同步")
            log.info("同步结果: %s", wecom.sync(days=SYNC_DAYS))
        except Exception as exc:
            log.error("每日同步失败: %s", exc)
        time.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    wecom.init_db()
    if os.environ.get("WECOM_DISABLE_SCHEDULER") != "1":
        threading.Thread(target=_scheduler, name="sync-scheduler", daemon=True).start()
    yield


app = FastAPI(
    title="WeCom Attendance API",
    description=(
        "企业微信打卡数据查询接口。\n\n"
        "- 公开只读，无需鉴权\n"
        "- 默认返回最近 30 个自然日（含今天）\n"
        "- 时区 Asia/Shanghai；时间范围含首尾日期\n"
        "- 源接口重复行已去重（同一 userid + 时间 + 类型 + 规则组）"
    ),
    version="1.1.0",
    root_path=ROOT_PATH,
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.method == "GET" and request.url.path.startswith("/api/"):
        if _rate_limited(_client_ip(request)):
            return JSONResponse({"detail": "rate limit exceeded, retry later"}, status_code=429)
    return await call_next(request)


@app.get("/")
def index():
    return {
        "service": "wecom-attendance",
        "description": "企业微信打卡数据 API（公开只读，默认最近 30 天）",
        "docs": f"{ROOT_PATH}/docs",
        "openapi": f"{ROOT_PATH}/openapi.json",
        "timezone": "Asia/Shanghai",
        "default_range": "最近 30 个自然日（含今天）",
        "rate_limit": f"{RATE_LIMIT} 次/分钟/IP",
        "endpoints": {
            "GET /api/v1/health": "服务与数据状态",
            "GET /api/v1/users": "成员与部门",
            "GET /api/v1/attendance": "打卡明细（start/end/userid/type/exception/department/include_missing/with_leave/limit/offset/order）",
            "GET /api/v1/attendance/summary": "按人汇总（含请假与缺卡解释）",
            "GET /api/v1/leaves": "请假/外出审批（start/end/userid/type/limit/offset）",
            "GET /api/v1/stats/daily": "按日统计（start/end/department）",
            "GET /api/v1/export.csv": "CSV 导出（start/end/department）",
            "GET /api/v1/sync/status": "同步记录",
            "POST /api/v1/sync": "手动同步（需 Bearer Token）",
        },
    }


@app.get("/api/v1/health")
def health():
    st = wecom.sync_status(1)
    return {
        "status": "ok",
        "records": st["records"],
        "users": st["users"],
        "leaves": st["leaves"],
        "first_record": st["first_record"],
        "last_record": st["last_record"],
        "last_success_at": st["last_success_at"],
        "timezone": "Asia/Shanghai",
    }


@app.get("/api/v1/users")
def users():
    with wecom.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT userid, name, departments, updated_at FROM users ORDER BY departments, name"
        ).fetchall()]
    return {"count": len(rows), "users": rows}


@app.get("/api/v1/attendance")
def attendance(
    start: str | None = Query(default=None, description="YYYY-MM-DD 或秒级时间戳，默认 29 天前"),
    end: str | None = Query(default=None, description="YYYY-MM-DD 或秒级时间戳，默认现在（含当天）"),
    userid: str | None = Query(default=None, description="多个用逗号分隔"),
    type: str | None = Query(default=None, description="上班打卡/下班打卡，多个用逗号分隔"),
    exception: bool | None = Query(default=None, description="true 仅异常，false 仅正常"),
    department: str | None = Query(default=None, description="部门名称模糊匹配"),
    include_missing: bool = Query(
        default=False,
        description="是否包含企微生成的“未打卡”缺卡标记（默认不包含，只返回真实打卡）",
    ),
    with_leave: bool = Query(
        default=False,
        description="是否附带当天的请假/外出审批信息（leaves、on_leave）",
    ),
    limit: int = Query(default=200, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
    order: str = Query(default="asc", pattern="^(asc|desc)$"),
):
    uids = [u.strip() for u in userid.split(",") if u.strip()] if userid else None
    types = [t.strip() for t in type.split(",") if t.strip()] if type else None
    try:
        return wecom.query_records(
            start, end, uids, types, exception, department, include_missing, with_leave,
            limit, offset, order
        )
    except ValueError as exc:
        raise HTTPException(400, f"参数格式错误: {exc}")


@app.get("/api/v1/attendance/summary")
def attendance_summary(
    start: str | None = None,
    end: str | None = None,
    department: str | None = None,
):
    try:
        return wecom.summary(start, end, department)
    except ValueError as exc:
        raise HTTPException(400, f"参数格式错误: {exc}")


@app.get("/api/v1/leaves")
def leaves(
    start: str | None = None,
    end: str | None = None,
    userid: str | None = Query(default=None, description="多个用逗号分隔"),
    type: str | None = Query(default=None, description="事假/病假/年假/其他等，多个用逗号分隔"),
    limit: int = Query(default=200, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
):
    uids = [u.strip() for u in userid.split(",") if u.strip()] if userid else None
    types = [t.strip() for t in type.split(",") if t.strip()] if type else None
    try:
        return wecom.query_leaves(start, end, uids, types, limit, offset)
    except ValueError as exc:
        raise HTTPException(400, f"参数格式错误: {exc}")


@app.get("/api/v1/stats/daily")
def stats_daily(
    start: str | None = None,
    end: str | None = None,
    department: str | None = None,
):
    try:
        return wecom.daily_stats(start, end, department)
    except ValueError as exc:
        raise HTTPException(400, f"参数格式错误: {exc}")


@app.get("/api/v1/sync/status")
def sync_status(limit: int = Query(default=10, ge=1, le=100)):
    return wecom.sync_status(limit)


@app.post("/api/v1/sync", dependencies=[Depends(require_token)])
def run_sync(days: int | None = Query(default=None, ge=1, le=365)):
    try:
        return wecom.sync(days=days)
    except Exception as exc:
        raise HTTPException(502, f"同步失败: {exc}")


@app.get("/api/v1/export.csv")
def export_csv(
    start: str | None = None,
    end: str | None = None,
    department: str | None = None,
    include_missing: bool = False,
):
    fields = ["userid", "name", "departments", "date", "checkin_time", "checkin_time_text",
              "checkin_type", "exception_type", "is_punch", "location_title", "deviceid", "groupname"]

    def generate():
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        yield buf.getvalue()
        offset = 0
        while True:
            buf.seek(0)
            buf.truncate(0)
            page = wecom.query_records(start, end, None, None, None, department,
                                       include_missing, limit=1000, offset=offset)
            for r in page["records"]:
                writer.writerow(r)
            yield buf.getvalue()
            offset += page["count"]
            if not page["has_more"] or page["count"] == 0:
                break

    filename = f"attendance_{start or 'latest'}_{end or 'latest'}.csv"
    return StreamingResponse(
        generate(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
