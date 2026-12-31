from __future__ import annotations
import os, sqlite3, time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

# Load .env (simple KEY=VALUE lines) before importing modules that read the environment.
_env = Path(__file__).resolve().parents[1] / ".env"
if _env.exists():
    for _l in _env.read_text(encoding="utf-8").splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _v = _l.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile, File, Form, Depends, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from . import security as sec
from . import ai_verify, assistant, allocator, db_models, maps_service, scene_analysis, tracking

ROOT = sec.ROOT
FRONTEND_DIR = ROOT / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    for m in sec.init_db(): print("[RescueNet]", m, flush=True)
    db_models.init_tables()
    yield


DEBUG = os.getenv("RESCUENET_DEBUG") == "1"
app = FastAPI(title="RescueNet API", version="3.0", lifespan=lifespan,
              docs_url="/docs" if DEBUG else None, redoc_url=None, openapi_url="/openapi.json" if DEBUG else None)
for d in ("css", "js", "icons"):
    app.mount(f"/{d}", StaticFiles(directory=FRONTEND_DIR / d), name=d)

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
       "font-src https://fonts.gstatic.com; "
       "img-src 'self' data: blob: https://*.tile.openstreetmap.org https://tile.openstreetmap.org https://cdnjs.cloudflare.com; "
       "connect-src 'self' ws: wss: https://router.project-osrm.org https://nominatim.openstreetmap.org; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")


@app.middleware("http")
async def guard(request: Request, call_next):
    # CSRF defence in depth: SameSite=Strict cookie + same-origin check + required custom header.
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
        if request.headers.get("x-requested-with") != "RescueNet":
            return JSONResponse({"detail": "Missing request header."}, status_code=403)
    resp = await call_next(request)
    resp.headers.update({
        "Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin", "Cross-Origin-Opener-Policy": "same-origin",
        "Permissions-Policy": "geolocation=(self), camera=(self), microphone=(), payment=()",
    })
    if request.url.path.startswith("/api/"): resp.headers["Cache-Control"] = "no-store"
    if sec.is_https(request): resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(x) for x in first.get("loc", []) if x not in ("body", "query"))
    msg = first.get("msg", "Invalid input").replace("Value error, ", "")
    return JSONResponse({"detail": f"{field}: {msg}" if field else msg}, status_code=422)


# ----------------------------------------------------------------------------- pages
@app.get("/")
def home(): return FileResponse(FRONTEND_DIR / "index.html", headers={"Cache-Control": "no-cache"})
@app.get("/manifest.webmanifest")
def manifest(): return FileResponse(FRONTEND_DIR / "manifest.webmanifest", media_type="application/manifest+json")
@app.get("/sw.js")
def service_worker(): return FileResponse(FRONTEND_DIR / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})
@app.get("/data/firstaid.json")
def firstaid(): return FileResponse(ROOT / "data" / "firstaid.json", media_type="application/json")
@app.get("/api/health")
def health(): return {"status": "ok", "service": "RescueNet API"}


# ----------------------------------------------------------------------------- auth
class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class RegisterBody(BaseModel):
    # extra="forbid": a request that tries to smuggle in {"role": "admin"} is rejected outright.
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=80)
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class ChangePasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=128)


def public(u): return {"email": u["email"], "name": u["name"], "role": u["role"]}


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request, response: Response):
    email, ip = body.email.lower(), sec.client_ip(request)
    with sec.connect() as c:
        sec.check_login_allowed(c, ip, email)
        row = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        ok = sec.verify_password(body.password, row["password_hash"] if row else sec.DUMMY_HASH)  # same cost either way
        if not row or not ok:
            sec.record_login_failure(c, ip, email)
            raise HTTPException(401, "Email or password is incorrect.")
        sec.clear_login_failures(c, ip, email)
        if sec.needs_rehash(row["password_hash"]):
            c.execute("UPDATE users SET password_hash=? WHERE email=?", (sec.hash_password(body.password), email))
        c.execute("UPDATE users SET last_login=? WHERE email=?", (int(time.time()), email))
        sec.start_session(c, response, request, email)
    return public(row)


@app.post("/api/auth/register", status_code=201)
def register(body: RegisterBody, request: Request, response: Response):
    email, name = body.email.lower(), " ".join(body.name.split())
    with sec.connect() as c:
        regkey = f"reg:{sec.client_ip(request)}"
        n, retry = sec._count(c, regkey, 3600)
        if n >= 8: sec.too_many(retry, "sign-up attempts")
        problems = sec.password_problems(body.password, email, name)
        if problems: raise HTTPException(422, "Password needs: " + "; ".join(problems) + ".")
        sec.hit(c, regkey)  # only well-formed attempts count; typos against the password rules are free
        try:  # role is hard-coded; admin-reserved addresses are refused by a database trigger.
            c.execute("INSERT INTO users (email,name,role,password_hash,created_at,last_login) VALUES (?,?,'user',?,?,?)",
                      (email, name, sec.hash_password(body.password), int(time.time()), int(time.time())))
        except sqlite3.IntegrityError as ex:
            if "reserved" in str(ex): raise HTTPException(403, "That email address cannot be used to create an account.")
            raise HTTPException(409, "An account with this email already exists.")
        sec.start_session(c, response, request, email)
    return {"email": email, "name": name, "role": "user"}


@app.get("/api/auth/me")
def me(user=Depends(sec.require_user)): return public(user)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    sec.end_session(request, response); return {"ok": True}


@app.post("/api/auth/change-password")
def change_password(body: ChangePasswordBody, request: Request, response: Response, user=Depends(sec.require_user)):
    with sec.connect() as c:
        sec.limit_api(c, f"pw:{user['email']}", 5, 900, "password change attempts")
        row = c.execute("SELECT password_hash FROM users WHERE email=?", (user["email"],)).fetchone()
        if not sec.verify_password(body.current_password, row["password_hash"]):
            raise HTTPException(401, "Current password is incorrect.")
        problems = sec.password_problems(body.new_password, user["email"], user["name"])
        if problems: raise HTTPException(422, "Password needs: " + "; ".join(problems) + ".")
        if body.new_password == body.current_password: raise HTTPException(422, "Choose a different password.")
        c.execute("UPDATE users SET password_hash=? WHERE email=?", (sec.hash_password(body.new_password), user["email"]))
        c.execute("DELETE FROM sessions WHERE email=?", (user["email"],))   # sign out every device
        sec.start_session(c, response, request, user["email"])              # keep this one signed in
    return {"ok": True, "message": "Password changed. Other devices were signed out."}


@app.post("/api/auth/logout-all")
def logout_all(request: Request, response: Response, user=Depends(sec.require_user)):
    sec.end_session(request, response, everywhere_for=user["email"]); return {"ok": True}


# ----------------------------------------------------------------------------- admin (server-enforced)
@app.get("/api/admin/users")
def admin_users(admin=Depends(sec.require_admin)):
    with sec.connect() as c:
        users = [dict(r) for r in c.execute(
            "SELECT email,name,role,created_at,last_login FROM users ORDER BY role, created_at DESC LIMIT 500")]
        wl = [r["email"] for r in c.execute("SELECT email FROM admin_whitelist ORDER BY email")]
    return {"users": users, "admin_whitelist": wl, "locked": True}


@app.post("/api/admin/reset-image-hashes")
def reset_hashes(admin=Depends(sec.require_admin)):
    with sec.connect() as c: c.execute("DELETE FROM image_hashes")
    return {"ok": True}


# ----------------------------------------------------------------------------- AI
@app.post("/api/ai/verify-image")
def verify_image(file: UploadFile = File(...), report_id: str | None = Form(None),
                 lat: float | None = Form(None), lon: float | None = Form(None), user=Depends(sec.require_user)):
    data = file.file.read(ai_verify.MAX_BYTES + 1)
    if len(data) > ai_verify.MAX_BYTES: raise HTTPException(413, "Image is larger than 5 MB.")
    if not data: raise HTTPException(400, "Empty file.")
    mime = ai_verify.sniff(data)  # real type from magic bytes; the client-sent type is not trusted
    if not mime: raise HTTPException(415, "File is not a valid JPG, PNG or WebP image.")
    if report_id and len(report_id) > 24: report_id = report_id[:24]
    with sec.connect() as c:
        sec.limit_api(c, f"img:{user['email']}", 20, 600, "photo checks")
        return ai_verify.verify(data, mime, c, user["email"], report_id, lat, lon)


@app.post("/api/ai/analyze-scene")
def analyze_scene_endpoint(file: UploadFile = File(...), user=Depends(sec.require_user)):
    data = file.file.read(ai_verify.MAX_BYTES + 1)
    if len(data) > ai_verify.MAX_BYTES:
        raise HTTPException(413, "Image is larger than 5 MB.")
    if not data:
        raise HTTPException(400, "Empty file.")
    if not ai_verify.sniff(data):
        raise HTTPException(415, "File is not a valid JPG, PNG or WebP image.")
    with sec.connect() as c:
        sec.limit_api(c, f"scene:{user['email']}", 20, 600, "scene analysis checks")
    return scene_analysis.analyze_scene(data)


class Turn(BaseModel):
    role: str = Field(max_length=10)
    text: str = Field(max_length=400)


class AskBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    message: str = Field(min_length=1, max_length=400)
    context: dict = {}
    history: list[Turn] = Field(default_factory=list, max_length=8)


@app.post("/api/ai/assistant")
def ask(body: AskBody, user=Depends(sec.require_user)):
    with sec.connect() as c: sec.limit_api(c, f"ask:{user['email']}", 40, 600, "assistant messages")
    ctx = {k: str(v)[:60] for k, v in (body.context or {}).items() if k in ("type", "injured", "severity", "eta")}
    return assistant.answer(body.message, ctx, [t.model_dump() for t in body.history])


# ----------------------------------------------------------------------------- maps & location
class RouteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin_lat: float = Field(ge=-90, le=90)
    origin_lon: float = Field(ge=-180, le=180)
    dest_lat: float = Field(ge=-90, le=90)
    dest_lon: float = Field(ge=-180, le=180)


class CompareOptionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius_m: int = Field(default=10000, ge=500, le=50000)


@app.get("/api/maps/ambulances")
def maps_ambulances(available_only: bool = False, u=Depends(sec.require_user)):
    return {"ambulances": db_models.list_ambulances(available_only=available_only)}


@app.get("/api/maps/nearby-hospitals")
def maps_nearby_hospitals(
    lat: float, lon: float, radius_m: int = 10000, u=Depends(sec.require_user)
):
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise HTTPException(422, "Invalid latitude or longitude.")
    with sec.connect() as c:
        sec.limit_api(c, f"maps:{u['email']}", 40, 600, "maps requests")
    try:
        hospitals = maps_service.find_nearby_hospitals(lat, lon, radius_m=radius_m)
        return {"hospitals": hospitals}
    except maps_service.MapsServiceError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.post("/api/maps/route")
def maps_route(body: RouteBody, u=Depends(sec.require_user)):
    with sec.connect() as c:
        sec.limit_api(c, f"maps:{u['email']}", 40, 600, "maps requests")
    try:
        return maps_service.compute_route(
            body.origin_lat, body.origin_lon, body.dest_lat, body.dest_lon
        )
    except maps_service.MapsServiceError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.post("/api/maps/compare")
def maps_compare(body: CompareOptionsBody, u=Depends(sec.require_user)):
    with sec.connect() as c:
        sec.limit_api(c, f"maps:{u['email']}", 30, 600, "maps comparison requests")
    try:
        ambulances = db_models.list_ambulances(available_only=True)
        hospitals = maps_service.find_nearby_hospitals(
            body.lat, body.lon, radius_m=body.radius_m
        )
        return maps_service.compare_ambulance_hospital_options(
            body.lat, body.lon, ambulances, hospitals
        )
    except maps_service.MapsServiceError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


# ----------------------------------------------------------------------------- allocator & hospitals
class RecommendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    incident_id: str = Field(min_length=1, max_length=40)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    need_icu: bool = False
    need_emergency: bool = True
    need_ventilator: bool = False
    min_beds: int = Field(default=1, ge=1, le=20)


class DecideAllocationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allocation_id: int = Field(ge=1)
    approve: bool
    note: str = Field(default="", max_length=300)


class HospitalAvailabilityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_online: bool = True
    availability_confirmed: bool = True
    icu_beds: int = Field(ge=0, le=500)
    available_beds: int = Field(ge=0, le=2000)
    emergency_available: bool = True
    ventilators: int = Field(ge=0, le=500)


@app.get("/api/allocator/hospitals")
def allocator_hospitals(u=Depends(sec.require_user)):
    return {"hospitals": db_models.list_hospitals()}


@app.patch("/api/admin/hospitals/{hospital_id}/availability")
def admin_update_hospital_availability(
    hospital_id: str, body: HospitalAvailabilityBody, u=Depends(sec.require_admin)
):
    now = int(time.time())
    with sec.connect() as c:
        row = c.execute("SELECT id FROM hospitals WHERE id = ?", (hospital_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Hospital not found.")
        c.execute(
            """
            UPDATE hospitals
            SET is_online=?, availability_confirmed=?, icu_beds=?, available_beds=?,
                emergency_available=?, ventilators=?, updated_at=?
            WHERE id=?
            """,
            (
                int(body.is_online),
                int(body.availability_confirmed),
                body.icu_beds,
                body.available_beds,
                int(body.emergency_available),
                body.ventilators,
                now,
                hospital_id,
            ),
        )
    return {"ok": True, "hospital_id": hospital_id, "updated_at": now}


@app.post("/api/allocator/recommend")
def allocator_recommend(body: RecommendBody, u=Depends(sec.require_user)):
    with sec.connect() as c:
        sec.limit_api(c, f"alloc:{u['email']}", 30, 600, "allocation requests")
    try:
        return allocator.recommend_allocation(
            incident_id=body.incident_id,
            lat=body.lat,
            lon=body.lon,
            requested_by=u["email"],
            need_icu=body.need_icu,
            need_emergency=body.need_emergency,
            need_ventilator=body.need_ventilator,
            min_beds=body.min_beds,
        )
    except maps_service.MapsServiceError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.post("/api/allocator/decide")
def allocator_decide(body: DecideAllocationBody, u=Depends(sec.require_admin)):
    try:
        return allocator.decide_allocation(
            allocation_id=body.allocation_id,
            dispatcher_email=u["email"],
            approve=body.approve,
            note=body.note,
        )
    except maps_service.MapsServiceError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.get("/api/allocator/audit")
def allocator_audit(limit: int = 50, u=Depends(sec.require_admin)):
    return {"audit": allocator.list_audit_log(limit=limit)}


# ----------------------------------------------------------------------------- live tracking
class TrackingUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    request_id: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, max_length=40)
    eta_min: int | None = Field(default=None, ge=0, le=600)


@app.post("/api/tracking/ambulances/{ambulance_id}/location")
async def tracking_update_location(
    ambulance_id: str, body: TrackingUpdateBody, request: Request
):
    user = sec.current_user(request)
    device_token = request.headers.get("x-ambulance-token")
    if not tracking.is_authorized_ambulance_personnel(user, device_token):
        raise HTTPException(
            403, "Only authorized ambulance personnel or administrators can update vehicle GPS."
        )
    actor = user["email"] if user else "ambulance-device"
    try:
        snap = tracking.update_ambulance_location(
            ambulance_id=ambulance_id,
            lat=body.lat,
            lon=body.lon,
            recorded_by=actor,
            request_id=body.request_id,
            status=body.status,
            eta_min=body.eta_min,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await tracking.hub.broadcast({"type": "location_update", **snap})
    return snap


@app.get("/api/tracking/ambulances/{ambulance_id}")
def tracking_snapshot(ambulance_id: str, u=Depends(sec.require_user)):
    try:
        return tracking.get_tracking_snapshot(ambulance_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.websocket("/ws/tracking")
async def tracking_ws(websocket: WebSocket):
    if not sec.current_user(websocket):
        await websocket.close(code=1008)
        return
    await tracking.hub.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        tracking.hub.disconnect(websocket)
