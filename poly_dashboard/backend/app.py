from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .assistant import AssistantService
from .auth import AuthStore, LoginRateLimiter, SESSION_COOKIE_NAME, SESSION_TTL_DAYS, env_flag
from .bot_history import build_bot_history, build_portfolio_history
from .bot_settings import BotSettingsManager
from .registry import BASE_DIR, BotRegistry, normalize_env
from .ssh_client import TelemetryManager
from .wallet import WalletStore, mask_proxy_url, utc_now_iso


class RegisterRequest(BaseModel):
    first_name: str
    last_name: str
    email: str
    password: str
    confirm_password: str
    language: str = "ru"
    timezone: str = "Asia/Tomsk"


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    language: str | None = None
    timezone: str | None = None
    two_factor_enabled: bool | None = None


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str


class WalletConnectRequest(BaseModel):
    wallet_address: str
    connection_mode: str = "watch_only"


class WalletProxyCheckRequest(BaseModel):
    proxy_url: str | None = None
    save_proxy: bool = True
    clear_proxy: bool = False


class WalletLimitsRequest(BaseModel):
    max_trade_usd: float | None = None
    daily_stop_loss_usd: float | None = None
    max_utilization_pct: float | None = None
    allowed_strategies: list[str] | None = None
    trading_mode: str | None = None
    confirm_live: bool = False


class WalletCredentialsRequest(BaseModel):
    api_key: str
    api_secret: str
    api_passphrase: str


class BotSettingsUpdateRequest(BaseModel):
    values: dict[str, Any]
    restart_container: bool = False


class WhaleToggleRequest(BaseModel):
    is_active: bool


class AssistantChatRequest(BaseModel):
    message: str
    env: str | None = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

FRONTEND_DIST = BASE_DIR / "frontend" / "dist"


def create_app(
    registry: BotRegistry | None = None,
    telemetry: TelemetryManager | None = None,
    auth_store: AuthStore | None = None,
    wallet_store: WalletStore | None = None,
    bot_settings_mgr: BotSettingsManager | None = None,
    assistant_service: AssistantService | None = None,
    enable_background_refresh: bool = True,
    prod_mode: bool | None = None,
    disable_registration: bool | None = None,
    require_auth_all: bool | None = None,
    cookie_secure: bool | None = None,
    login_rate_limiter: LoginRateLimiter | None = None,
) -> FastAPI:
    is_prod = env_flag("POLYHUB_PROD_MODE", False) if prod_mode is None else bool(prod_mode)
    reg_disabled = (
        env_flag("POLYHUB_DISABLE_REGISTRATION", is_prod)
        if disable_registration is None
        else bool(disable_registration)
    )
    auth_required_all = (
        env_flag("POLYHUB_REQUIRE_AUTH", is_prod)
        if require_auth_all is None
        else bool(require_auth_all)
    )
    secure_cookie_default = (
        env_flag("POLYHUB_COOKIE_SECURE", is_prod)
        if cookie_secure is None
        else bool(cookie_secure)
    )
    rate_limiter = login_rate_limiter or LoginRateLimiter(
        max_attempts=int(os.getenv("POLYHUB_LOGIN_MAX_ATTEMPTS", "5") or "5"),
        window_seconds=int(os.getenv("POLYHUB_LOGIN_WINDOW_SEC", "300") or "300"),
        block_seconds=int(os.getenv("POLYHUB_LOGIN_BLOCK_SEC", "300") or "300"),
    )

    reg = registry or BotRegistry()
    mgr = telemetry or TelemetryManager(reg)
    auth = auth_store or AuthStore(disable_demo=env_flag("POLYHUB_DISABLE_DEMO", is_prod))

    async def _server_geoblock_checker(proxy_url: str | None) -> dict[str, Any]:
        checked_at = utc_now_iso()
        remote_cmd = f"python3 {reg.get_collector_path()} --action geoblock --proxy-stdin"
        stdin_payload = json.dumps({"proxy_url": proxy_url or ""})
        try:
            rc, stdout, stderr, _ms = await asyncio.to_thread(
                mgr._ssh_runner,
                reg.get_ssh_host(),
                remote_cmd,
                stdin_payload,
                12.0,
            )
            if rc != 0:
                return {
                    "ok": False,
                    "status": "ERROR",
                    "blocked": True,
                    "ip": "",
                    "country": "",
                    "region": "",
                    "proxy_masked": mask_proxy_url(proxy_url),
                    "checked_at": checked_at,
                    "error": (stderr or f"ssh_rc={rc}").strip()[:240],
                }
            data = json.loads((stdout or "").strip() or "{}")
            blocked_val = data.get("blocked")
            if blocked_val is None:
                return {
                    "ok": False,
                    "status": "ERROR",
                    "blocked": True,
                    "ip": str(data.get("ip") or ""),
                    "country": str(data.get("country") or ""),
                    "region": str(data.get("region") or ""),
                    "proxy_masked": str(data.get("proxy_masked") or mask_proxy_url(proxy_url)),
                    "checked_at": str(data.get("checked_at") or checked_at),
                    "error": str(data.get("error") or "geoblock_unavailable")[:240],
                }
            blocked = bool(blocked_val)
            return {
                "ok": True,
                "status": "BLOCKED" if blocked else "ALLOWED",
                "blocked": blocked,
                "ip": str(data.get("ip") or ""),
                "country": str(data.get("country") or ""),
                "region": str(data.get("region") or ""),
                "proxy_masked": str(data.get("proxy_masked") or mask_proxy_url(proxy_url)),
                "checked_at": str(data.get("checked_at") or checked_at),
                "error": None,
            }
        except Exception as exc:
            err_msg = str(exc)
            if proxy_url:
                err_msg = err_msg.replace(proxy_url, mask_proxy_url(proxy_url))
            return {
                "ok": False,
                "status": "ERROR",
                "blocked": True,
                "ip": "",
                "country": "",
                "region": "",
                "proxy_masked": mask_proxy_url(proxy_url),
                "checked_at": checked_at,
                "error": err_msg[:240],
            }

    wallet = wallet_store or WalletStore(
        db_path=auth.db_path,
        server_geoblock_checker=_server_geoblock_checker,
    )
    bot_settings = bot_settings_mgr or BotSettingsManager(
        registry=reg,
        db_path=auth.db_path,
        ssh_runner=mgr._ssh_runner,
    )
    assistant = assistant_service or AssistantService(db_path=auth.db_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_background_refresh:
            await mgr.start()
        try:
            yield
        finally:
            if enable_background_refresh:
                await mgr.stop()
            await assistant.aclose()

    app = FastAPI(
        title="PolyHub — Центр управления ботами",
        version="1.0.0",
        lifespan=lifespan,
    )

    allowed_origins_raw = os.getenv("POLYHUB_ALLOWED_ORIGINS", "").strip()
    allowed_origins = [o.strip() for o in allowed_origins_raw.split(",") if o.strip()]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_origin_regex=r"^http://(127\.0\.0\.1|localhost):\d+$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        is_https = (
            secure_cookie_default
            or request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
        )
        if is_https:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp

    app.state.registry = reg
    app.state.telemetry = mgr
    app.state.auth = auth
    app.state.wallet = wallet

    def _client_ip(request: Request) -> str:
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
        xri = (request.headers.get("x-real-ip") or "").strip()
        if xri:
            return xri
        return request.client.host if request.client else "127.0.0.1"

    def _extract_token(request: Request) -> str | None:
        header = request.headers.get("Authorization") or ""
        if header.lower().startswith("bearer "):
            tok = header[7:].strip()
            if tok:
                return tok
        return request.cookies.get(SESSION_COOKIE_NAME)

    def _set_session_cookie(request: Request, response: Response, token: str) -> None:
        is_https = (
            secure_cookie_default
            or request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
        )
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            secure=is_https,
            samesite="lax",
            max_age=SESSION_TTL_DAYS * 86400,
            path="/",
        )

    def _require_auth(request: Request) -> tuple[dict[str, Any], dict[str, Any]]:
        res = auth.get_session_and_user(_extract_token(request))
        if res is None:
            raise HTTPException(status_code=401, detail="not_authenticated")
        return res

    @app.get("/api/auth/config")
    async def api_auth_config() -> dict[str, Any]:
        return {
            "ok": True,
            "demo_enabled": not auth.disable_demo,
            "registration_enabled": not reg_disabled,
            "prod_mode": is_prod,
        }

    @app.post("/api/auth/register")
    async def api_auth_register(body: RegisterRequest, request: Request, response: Response) -> dict[str, Any]:
        if reg_disabled:
            raise HTTPException(status_code=403, detail="registration_disabled")
        try:
            user = auth.register_user(
                first_name=body.first_name,
                last_name=body.last_name,
                email=body.email,
                password=body.password,
                confirm_password=body.confirm_password,
                language=body.language,
                timezone_name=body.timezone,
            )
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        token, session = auth.create_session(
            user["id"],
            user_agent=request.headers.get("User-Agent"),
            ip_address=_client_ip(request),
        )
        _set_session_cookie(request, response, token)
        return {"ok": True, "user": user, "token": token, "session": session}

    @app.post("/api/auth/login")
    async def api_auth_login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        client_ip = _client_ip(request)
        allowed, retry_after = rate_limiter.check(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="rate_limited",
                headers={"Retry-After": str(retry_after)},
            )
        user = auth.authenticate(body.email, body.password)
        if user is None:
            rate_limiter.record_failure(client_ip)
            raise HTTPException(status_code=401, detail="invalid_credentials")
        rate_limiter.reset(client_ip)
        token, session = auth.create_session(
            user["id"],
            user_agent=request.headers.get("User-Agent"),
            ip_address=client_ip,
        )
        _set_session_cookie(request, response, token)
        return {"ok": True, "user": user, "token": token, "session": session}

    @app.post("/api/auth/demo")
    async def api_auth_demo(request: Request, response: Response) -> dict[str, Any]:
        try:
            user = auth.get_demo_user()
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        token, session = auth.create_session(
            user["id"],
            user_agent=request.headers.get("User-Agent"),
            ip_address=_client_ip(request),
        )
        _set_session_cookie(request, response, token)
        return {"ok": True, "user": user, "token": token, "session": session}

    @app.post("/api/auth/logout")
    async def api_auth_logout(request: Request, response: Response) -> dict[str, Any]:
        auth.delete_session(_extract_token(request))
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            secure=secure_cookie_default,
            samesite="lax",
        )
        return {"ok": True}

    @app.get("/api/auth/me")
    async def api_auth_me(request: Request) -> dict[str, Any]:
        session, user = _require_auth(request)
        return {"ok": True, "user": user, "session": session}

    @app.patch("/api/auth/profile")
    async def api_auth_profile(body: ProfileUpdateRequest, request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        try:
            updated = auth.update_profile(
                user["id"],
                first_name=body.first_name,
                last_name=body.last_name,
                email=body.email,
                language=body.language,
                timezone_name=body.timezone,
                two_factor_enabled=body.two_factor_enabled,
            )
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "user": updated}

    @app.post("/api/auth/password")
    async def api_auth_password(body: PasswordChangeRequest, request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        try:
            auth.change_password(
                user["id"],
                current_password=body.current_password,
                new_password=body.new_password,
                confirm_password=body.confirm_password,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.get("/api/auth/sessions")
    async def api_auth_sessions(request: Request) -> dict[str, Any]:
        session, user = _require_auth(request)
        items = auth.list_sessions(user["id"], session["id"])
        return {"ok": True, "sessions": items}

    @app.post("/api/auth/sessions/revoke-others")
    async def api_auth_revoke_others(request: Request) -> dict[str, Any]:
        session, user = _require_auth(request)
        revoked = auth.revoke_other_sessions(user["id"], session["id"])
        items = auth.list_sessions(user["id"], session["id"])
        return {"ok": True, "revoked_count": revoked, "sessions": items}

    # Wallet & Live-Mode Readiness Endpoints
    @app.get("/api/wallet/status")
    async def api_wallet_status(
        request: Request,
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        _session, user = _require_auth(request)
        data = await wallet.get_status(user["id"], force_refresh=refresh)
        return {"ok": True, "wallet": data}

    @app.post("/api/wallet/connect")
    async def api_wallet_connect(body: WalletConnectRequest, request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        try:
            data = await wallet.connect_wallet(
                user["id"],
                wallet_address=body.wallet_address,
                connection_mode=body.connection_mode,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "wallet": data}

    @app.post("/api/wallet/disconnect")
    async def api_wallet_disconnect(request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        data = await wallet.disconnect_wallet(user["id"])
        return {"ok": True, "wallet": data}

    @app.post("/api/wallet/check-proxy")
    async def api_wallet_check_proxy(body: WalletProxyCheckRequest, request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        try:
            res = await wallet.check_and_save_proxy(
                user["id"],
                proxy_url=body.proxy_url,
                save_proxy=body.save_proxy,
                clear_proxy=body.clear_proxy,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return res

    @app.patch("/api/wallet/limits")
    async def api_wallet_limits(body: WalletLimitsRequest, request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        try:
            data = await wallet.update_limits_and_mode(
                user["id"],
                max_trade_usd=body.max_trade_usd,
                daily_stop_loss_usd=body.daily_stop_loss_usd,
                max_utilization_pct=body.max_utilization_pct,
                allowed_strategies=body.allowed_strategies,
                trading_mode=body.trading_mode,
                confirm_live=body.confirm_live,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "wallet": data}

    @app.post("/api/wallet/credentials")
    async def api_wallet_credentials(body: WalletCredentialsRequest, request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        try:
            data = await wallet.save_clob_credentials(
                user["id"],
                api_key=body.api_key,
                api_secret=body.api_secret,
                api_passphrase=body.api_passphrase,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "wallet": data}

    @app.delete("/api/wallet/credentials")
    async def api_wallet_credentials_delete(request: Request) -> dict[str, Any]:
        _session, user = _require_auth(request)
        data = await wallet.delete_clob_credentials(user["id"])
        return {"ok": True, "wallet": data}

    @app.api_route("/api/health", methods=["GET", "HEAD"])
    async def api_health() -> dict[str, Any]:
        if is_prod:
            return {
                "ok": True,
                "service": "poly_dashboard",
                "mode": mgr.get_ssh_meta().get("mode", "local"),
                "frontend_built": (FRONTEND_DIST / "index.html").exists(),
            }
        return {
            "ok": True,
            "service": "poly_dashboard",
            "ssh": mgr.get_ssh_meta(),
            "frontend_built": (FRONTEND_DIST / "index.html").exists(),
        }

    @app.get("/api/snapshot")
    async def api_snapshot(
        request: Request,
        env: str = Query(default="paper"),
    ) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        return await mgr.get_snapshot(env=normalize_env(env))

    @app.post("/api/refresh")
    async def api_refresh(
        request: Request,
        env: str = Query(default="paper"),
    ) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        return await mgr.refresh(force=True, env=normalize_env(env))

    @app.get("/api/registry")
    async def api_registry(request: Request) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        return reg.get_onboarding_info()

    @app.get("/api/bots/{bot_id}")
    async def api_bot_detail(
        bot_id: str,
        request: Request,
        env: str | None = Query(default=None),
        period: str = Query(default="24h"),
        tz: str = Query(default="Asia/Tomsk"),
    ) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        target_env = normalize_env(env) if env is not None else reg.get_bot_env(bot_id)
        snap = await mgr.get_snapshot(env=target_env)
        bot = next((b for b in snap.get("bots", []) if b.get("id") == bot_id), None)
        if bot is None:
            raise HTTPException(status_code=404, detail=f"Bot '{bot_id}' not found in env '{target_env}'")
        try:
            history = build_bot_history(
                bot,
                snap.get("collected_at"),
                period=period,
                tz_name=tz,
                env=target_env,
                events=snap.get("events"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "env": target_env,
            "collected_at": snap.get("collected_at"),
            "ssh": snap.get("ssh"),
            "bot": bot,
            "history": history,
        }

    @app.get("/api/bots/{bot_id}/history")
    async def api_bot_history(
        bot_id: str,
        request: Request,
        env: str | None = Query(default=None),
        period: str = Query(default="24h"),
        tz: str = Query(default="Asia/Tomsk"),
    ) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        target_env = normalize_env(env) if env is not None else reg.get_bot_env(bot_id)
        snap = await mgr.get_snapshot(env=target_env)
        bot = next((b for b in snap.get("bots", []) if b.get("id") == bot_id), None)
        if bot is None:
            raise HTTPException(status_code=404, detail=f"Bot '{bot_id}' not found in env '{target_env}'")
        try:
            history = build_bot_history(
                bot,
                snap.get("collected_at"),
                period=period,
                tz_name=tz,
                env=target_env,
                events=snap.get("events"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "env": target_env,
            "collected_at": snap.get("collected_at"),
            "history": history,
        }

    @app.get("/api/portfolio/history")
    async def api_portfolio_history(
        request: Request,
        env: str = Query(default="paper"),
        period: str = Query(default="24h"),
        tz: str = Query(default="Asia/Tomsk"),
    ) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        target_env = normalize_env(env)
        snap = await mgr.get_snapshot(env=target_env)
        try:
            history = build_portfolio_history(
                snap,
                period=period,
                tz_name=tz,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "env": target_env,
            "collected_at": snap.get("collected_at"),
            "history": history,
        }

    @app.get("/api/bots/{bot_id}/settings")
    async def api_get_bot_settings(
        bot_id: str,
        request: Request,
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        _require_auth(request)
        try:
            return await bot_settings.get_settings(bot_id, force_refresh=refresh)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/bots/{bot_id}/settings")
    async def api_update_bot_settings(
        bot_id: str,
        body: BotSettingsUpdateRequest,
        request: Request,
    ) -> dict[str, Any]:
        _session, user = _require_auth(request)
        user_label = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or str(
            user.get("email") or "user"
        )
        try:
            res = await bot_settings.update_settings(
                bot_id,
                values=body.values,
                restart_container=body.restart_container,
                user_id=user.get("id"),
                user_label=user_label,
            )
            if res.get("restarted"):
                await mgr.refresh(force=True, env=reg.get_bot_env(bot_id))
            return res
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/bots/{bot_id}/whales/{address}/toggle")
    async def api_toggle_copy_whale(
        bot_id: str,
        address: str,
        body: WhaleToggleRequest,
        request: Request,
    ) -> dict[str, Any]:
        _session, user = _require_auth(request)
        user_label = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or str(
            user.get("email") or "user"
        )
        try:
            toggle_res = await bot_settings.toggle_copy_whale(
                bot_id,
                address=address,
                is_active=body.is_active,
                user_id=user.get("id"),
                user_label=user_label,
            )
            snapshot = await mgr.refresh(force=True, env=reg.get_bot_env(bot_id))
            return {
                "ok": True,
                "whale": toggle_res,
                "snapshot": snapshot,
            }
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/bots/{bot_id}/pause")
    async def api_pause_bot(bot_id: str, request: Request) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        try:
            return await mgr.toggle_bot(bot_id, "pause")
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/bots/{bot_id}/resume")
    async def api_resume_bot(bot_id: str, request: Request) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        try:
            return await mgr.toggle_bot(bot_id, "resume")
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/events")
    async def api_events(
        request: Request,
        env: str = Query(default="paper"),
        bot_id: str | None = Query(default=None),
        action: str | None = Query(default=None),
        hide_skips: bool = Query(default=False),
        q: str | None = Query(default=None),
        limit: int = Query(default=150, ge=1, le=500),
    ) -> dict[str, Any]:
        if auth_required_all:
            _require_auth(request)
        snap = await mgr.get_snapshot(env=normalize_env(env))
        events: list[dict[str, Any]] = list(snap.get("events", []))

        if bot_id and bot_id != "all":
            events = [e for e in events if e.get("bot_id") == bot_id]
        if hide_skips:
            events = [e for e in events if not str(e.get("action") or "").startswith("SKIP_")]
        if action and action != "all":
            if action == "SKIP_*":
                events = [e for e in events if str(e.get("action") or "").startswith("SKIP_")]
            else:
                events = [e for e in events if e.get("action") == action]
        if q and q.strip():
            needle = q.strip().lower()
            events = [
                e
                for e in events
                if needle in str(e.get("title") or "").lower()
                or needle in str(e.get("subtitle") or "").lower()
                or needle in str(e.get("note") or "").lower()
                or needle in str(e.get("action") or "").lower()
            ]

        return {
            "collected_at": snap.get("collected_at"),
            "total": len(events),
            "events": events[:limit],
        }

    @app.get("/api/assistant/history")
    async def api_assistant_history(
        request: Request,
        env: str = Query(default="paper"),
    ) -> dict[str, Any]:
        _session, user = _require_auth(request)
        return assistant.get_history(user["id"], env=normalize_env(env))

    @app.delete("/api/assistant/history")
    async def api_assistant_clear(
        request: Request,
        env: str = Query(default="paper"),
    ) -> dict[str, Any]:
        _session, user = _require_auth(request)
        return assistant.clear_history(user["id"], env=normalize_env(env))

    @app.post("/api/assistant/chat")
    async def api_assistant_chat(
        body: AssistantChatRequest,
        request: Request,
        env: str | None = Query(default=None),
    ) -> dict[str, Any]:
        _session, user = _require_auth(request)
        target_env = normalize_env(env or body.env)
        try:
            snap = await mgr.get_snapshot(env=target_env)
            return await assistant.chat(user["id"], body.message, snap, env=target_env)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            msg = str(exc)
            retry = msg.split(":", 1)[1] if ":" in msg else "60"
            raise HTTPException(
                status_code=429,
                detail="rate_limited",
                headers={"Retry-After": retry},
            ) from exc

    # Static assets & SPA fallback (mounted after API routes)
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    public_media_types = {
        ".ico": "image/x-icon",
        ".png": "image/png",
        ".webmanifest": "application/manifest+json",
        ".webp": "image/webp",
        ".svg": "image/svg+xml",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }

    public_brand_files = {
        "favicon.ico",
        "favicon-16x16.png",
        "favicon-32x32.png",
        "favicon-48x48.png",
        "logo-rounded-128.png",
        "logo-rounded-512.png",
        "apple-touch-icon.png",
        "icon-192.png",
        "icon-512.png",
        "manifest.webmanifest",
        "manifest.json",
    }

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)

        dist_root = FRONTEND_DIST.resolve()
        clean_path = full_path.lstrip("/")
        if clean_path:
            candidate = (FRONTEND_DIST / clean_path).resolve()
            is_inside_dist = candidate == dist_root or dist_root in candidate.parents
            if is_inside_dist and candidate.is_file():
                media_type = (
                    "application/manifest+json"
                    if clean_path == "manifest.json"
                    else public_media_types.get(candidate.suffix.lower())
                )
                headers = {"Cache-Control": "public, max-age=86400"} if clean_path in public_brand_files else None
                return FileResponse(str(candidate), media_type=media_type, headers=headers)
            if clean_path in public_brand_files or candidate.suffix.lower() in public_media_types:
                return JSONResponse({"detail": "Asset not found"}, status_code=404)

        index_html = FRONTEND_DIST / "index.html"
        if not index_html.exists():
            return JSONResponse(
                {
                    "detail": "Frontend build not found. Run 'npm run build' in poly_dashboard/frontend.",
                },
                status_code=503,
            )
        return FileResponse(str(index_html))

    return app


app = create_app()
