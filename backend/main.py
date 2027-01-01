#!/usr/bin/env python3
"""
Clean main application entry point for the coachiq backend.

This module provides a simplified FastAPI application setup with proper
initialization order to avoid metrics collisions and circular imports.
"""

import json
import logging
import os
import platform
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from backend.api.router_config import configure_routers
from backend.core.composition_root import CompositionRoot
from backend.core.config import Settings, get_settings, is_real_secret, resolve_project_path
from backend.core.http_navigation import (
    accepts_html,
    is_hashed_spa_javascript_path,
    iter_registered_routes,
    route_family,
    safe_spa_file_path,
)
from backend.core.logging_config import setup_early_logging
from backend.core.metrics import initialize_backend_metrics
from backend.core.security_config_validator import validate_security_config
from backend.core.security_hardening import configure_security_hardening

# CAN Tools Services
# from backend.integrations.registration import register_custom_features  # No longer needed - all services in composition root
from backend.middleware.auth import AuthenticationMiddleware
from backend.middleware.csrf_protection import CSRFProtectionMiddleware
from backend.middleware.logging_middleware import LoggingMiddleware

# CORS handling moved to Caddy edge layer - see config/Caddyfile.example
from backend.middleware.rate_limiting import limiter, rate_limit_exceeded_handler
from backend.middleware.validation import RuntimeValidationMiddleware
from backend.monitoring import get_health_monitoring_summary, record_health_probe

# Group 2 repository imports

# Phase 4 service imports

# Group 2 service imports

# CANService import removed - not used in this file

# Set up early logging before anything else
setup_early_logging()

logger = logging.getLogger(__name__)

# Store startup time for health checks
SERVER_START_TIME = time.time()

_DEVELOPMENT_CSRF_SECRET = "development-only-csrf-secret-do-not-use-in-production"  # noqa: S105
_SPA_FALLBACK_ROUTE_NAME = "spa_fallback"
_SPA_REVALIDATE_FILENAMES = frozenset(
    {
        "index.html",
        "manifest.webmanifest",
        "coachiq-sw.js",
        "sw.js",
        "stale-asset-recovery.js",
    }
)
_SERVICE_WORKER_FILENAMES = frozenset({"coachiq-sw.js", "sw.js"})


def _spa_file_response(path: Path) -> FileResponse:
    """Serve mutable SPA entry files without browser or edge cache pinning."""
    headers: dict[str, str] = {}
    if path.name in _SPA_REVALIDATE_FILENAMES:
        headers.update(
            {
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Expires": "0",
                "Pragma": "no-cache",
            }
        )
    if path.name in _SERVICE_WORKER_FILENAMES:
        headers["Service-Worker-Allowed"] = "/"
    return FileResponse(path, headers=headers)


def _derive_reserved_route_families(app: FastAPI) -> frozenset[str]:
    """Derive non-SPA root families from routes already registered on the app."""
    families: set[str] = set()
    for route in iter_registered_routes(app):
        if getattr(route, "name", None) == _SPA_FALLBACK_ROUTE_NAME:
            continue
        family = route_family(getattr(route, "path", None) or "")
        if family:
            families.add(family)
    return frozenset(families)


def configure_spa_fallback(app: FastAPI, settings: Settings | None = None) -> bool:
    """Register the built React SPA fallback as the final app route when available."""
    active_settings = settings or get_settings()
    spa_dir = resolve_project_path(active_settings.static_dir)
    index_path = spa_dir / "index.html"
    recovery_path = spa_dir / "stale-asset-recovery.js"

    if not index_path.is_file():
        logger.info("SPA fallback not mounted; index.html not found at %s", index_path)
        return False

    if any(
        getattr(route, "name", None) == _SPA_FALLBACK_ROUTE_NAME
        for route in iter_registered_routes(app)
    ):
        logger.info("SPA fallback already mounted from %s", spa_dir)
        return True

    reserved_families = _derive_reserved_route_families(app)
    app.state.spa_static_dir = spa_dir
    app.state.spa_reserved_route_families = reserved_families

    async def spa_fallback(request: Request, spa_path: str) -> Response:
        request_path = f"/{spa_path}" if spa_path else "/"
        route_family_value = route_family(request_path)

        if route_family_value in reserved_families:
            raise HTTPException(status_code=404, detail="Not Found")

        asset_path = safe_spa_file_path(spa_dir, request_path)
        if asset_path:
            return _spa_file_response(asset_path)

        if is_hashed_spa_javascript_path(request_path) and recovery_path.is_file():
            logger.warning("Serving stale SPA asset recovery for %s", request_path)
            return _spa_file_response(recovery_path)

        if accepts_html(request):
            return _spa_file_response(index_path)

        raise HTTPException(status_code=404, detail="Not Found")

    add_api_route = cast("Any", app).add_api_route
    add_api_route(
        "/{spa_path:path}",
        spa_fallback,
        methods=["GET", "HEAD"],
        include_in_schema=False,
        name=_SPA_FALLBACK_ROUTE_NAME,
    )

    logger.info("SPA fallback mounted from %s", spa_dir)
    return True


def _resolve_csrf_secret(settings: Settings) -> str:
    """Resolve the CSRF signing secret, failing closed outside development."""
    if settings.auth.secret_key:
        return settings.auth.secret_key

    security_secret = (
        settings.security.secret_key.get_secret_value() if settings.security.secret_key else ""
    )
    if is_real_secret(security_secret):
        return security_secret

    if settings.is_development():
        return _DEVELOPMENT_CSRF_SECRET

    msg = (
        "CSRF secret key is required when CSRF protection is enabled. "
        "Set COACHIQ_AUTH__SECRET_KEY or COACHIQ_SECURITY__SECRET_KEY to a secure "
        "random value. Generate one with: openssl rand -hex 32"
    )
    raise RuntimeError(msg)


def _create_database_engine():
    """Create a database engine instance."""
    from backend.core.config import get_settings
    from backend.services.database.database_engine import DatabaseEngine

    settings = get_settings()
    return DatabaseEngine(settings)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Application lifespan manager with composition-root integration.

    Handles startup and shutdown logic using the composition root for
    improved dependency management and orchestrated service lifecycle.
    """
    logger.info("Starting coachiq backend application")

    composition_root = CompositionRoot()
    router_sidecar_server = None

    # Initialize the module-level composition root for dependency injection.
    from backend.core.dependencies import initialize_composition_root, reset_composition_root

    initialize_composition_root(composition_root)

    # Initialize backend metrics FIRST to avoid collisions
    initialize_backend_metrics()

    try:
        # Execute orchestrated startup through the composition root.
        await composition_root.startup()

        settings = composition_root.services.settings
        router_sidecar_service = composition_root.services.router_sidecar_service
        if settings.router_sidecar.enabled:
            from backend.integrations.router_sidecar.server import RouterSidecarServer

            router_sidecar_server = RouterSidecarServer(
                settings.router_sidecar,
                router_sidecar_service.app,
            )
            await router_sidecar_server.start()

        command_guardrail_service = composition_root.services.command_guardrail_service
        if not command_guardrail_service:
            logger.error(
                "CommandGuardrailService not found in CompositionRoot - emergency stop coordination unavailable"
            )

        # Get services from registry
        rvc_config_provider = composition_root.services.rvc_config
        security_event_manager = composition_root.services.security_event_manager

        # Validate security configuration - fail fast in production
        if not settings.is_development():
            logger.info("Validating security configuration for production mode")
            if not validate_security_config(settings):
                msg = (
                    "Security configuration validation failed - refusing to start "
                    "in production mode. See errors above."
                )
                raise RuntimeError(msg)

        logger.info("CompositionRoot startup completed successfully")
        logger.info(f"RVC Config Summary: {rvc_config_provider.get_configuration_summary()}")

        metrics = composition_root.get_startup_metrics()
        logger.info("CompositionRoot Startup Metrics:")
        logger.info("  Total startup time: %.2fms", metrics.get("total_startup_time_ms", 0))
        logger.info("  Service count: %d", metrics.get("service_count", 0))
        logger.info("  Startup errors: %s", metrics.get("startup_errors", {}))
        slowest = metrics.get("slowest_services", [])
        if slowest:
            logger.info("  Slowest services:")
            for service_name, timing in slowest[:5]:
                logger.info("    - %s: %.2fms", service_name, timing)

        # Get services from composition root
        websocket_manager = composition_root.services.websocket_manager
        entity_manager_service = composition_root.services.entity_manager_service

        if not websocket_manager or not entity_manager_service:
            msg = "Required services (websocket, entity_manager) failed to initialize"
            raise RuntimeError(msg)

        # Attach the SSE log-stream handler (ring buffer + /api/logs/stream fan-out)
        # now that the event loop is running.
        from backend.services.logging.log_stream import setup_log_streaming

        setup_log_streaming()
        logger.info("SSE log streaming integration completed")

        # Authentication middleware will be configured dynamically via the middleware itself

        # Services are now accessed via composition root and dependency injection

        # Initialize Security WebSocket Handler with dependency injection
        # ARCHITECTURE NOTE: The SecurityWebSocketHandler is created as a singleton
        # instance for the entire application lifespan. This ensures it can register
        # its listeners with the SecurityEventManager at startup and not miss any
        # events that occur before the first client connects.
        #
        # CRITICAL LIMITATION: This approach is only safe in a SINGLE-PROCESS
        # environment. In a multi-process setup, each worker would have its own
        # handler instance, and events would not be broadcast to clients connected
        # to other workers.
        #
        # MIGRATION PATH: To support multiple workers, replace with a message broker
        # backend (e.g., Redis Pub/Sub) using a library like encode/broadcaster.
        from backend.websocket.security_handler import SecurityWebSocketHandler

        security_websocket_handler = SecurityWebSocketHandler(event_manager=security_event_manager)
        await security_websocket_handler.startup()
        # Security websocket handler is available via composition root
        logger.info("Security WebSocket handler initialized with dependency injection")

        # Analytics dashboard service now started via composition root lifecycle

        # Safety monitoring already started during service initialization
        logger.info("Safety monitoring active via composition root")

        logger.info("Backend services initialized successfully")

        yield

    except Exception as e:
        logger.error("Error during application startup: %s", e)
        raise
    finally:
        # Cleanup with composition root orchestration
        logger.info("Shutting down coachiq backend application")

        # Services shutdown is now handled by composition root
        # Individual service shutdown calls removed - composition root handles proper shutdown order

        # Shutdown Security WebSocket handler
        # Use composition root for orchestrated shutdown
        try:
            if router_sidecar_server is not None:
                await router_sidecar_server.stop()
            logger.info("Using CompositionRoot for orchestrated shutdown")
            await composition_root.shutdown()
        except Exception:
            logger.exception("Error during composition root shutdown")
        finally:
            # Allow this process to boot another app instance (TestClient
            # enters/exits the lifespan once per test).
            reset_composition_root(composition_root)

        logger.info("Backend services stopped")


def create_app() -> FastAPI:
    """
    Create and configure the FastAPI application.

    Returns:
        Configured FastAPI application instance
    """
    app = FastAPI(
        title="CoachIQ Backend",
        description="Modernized backend API for RV-C CANbus monitoring and control",
        version="2.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    # CORS handling moved to Caddy edge layer for better performance
    # See config/Caddyfile.example for CORS configuration

    # Add network security middleware for RV-C protection (FIRST for security)
    # Configuration will be loaded from security config service during runtime
    settings = get_settings()

    # Determine HTTPS configuration based on environment and explicit settings
    is_dev_mode = settings.is_development()
    is_behind_trusted_proxy = settings.security.tls_termination_is_external

    # The proxy will handle the redirect, or we're in dev mode
    disable_https_redirect = is_dev_mode or is_behind_trusted_proxy

    # Require HTTPS validation for defense-in-depth, except in development mode
    # In production with external TLS, this protects against requests that bypass the proxy
    # In development mode, allow HTTP for convenience
    require_https_validation = not is_dev_mode

    # Log security configuration for audit trail
    if is_behind_trusted_proxy:
        logger.warning(
            "Security Configuration: External TLS termination enabled. "
            "Operator is responsible for HTTPS redirection and HSTS. "
            "Application MUST be run with proxy headers support enabled.",
            extra={
                "event": "security_configuration",
                "tls_termination": "external",
                "https_redirect": "disabled",
                "proxy_headers_required": True,
            },
        )
    else:
        mode = "development" if is_dev_mode else "production"
        logger.info(
            f"Security Configuration: Application is self-enforcing HTTPS in {mode} mode.",
            extra={
                "event": "security_configuration",
                "tls_termination": "internal",
                "https_redirect": "enabled" if not disable_https_redirect else "disabled",
                "mode": mode,
            },
        )

    # Add comprehensive logging middleware
    # This should be one of the first middleware to capture all requests
    app.add_middleware(
        LoggingMiddleware,
        exclude_paths=[
            "/healthz",
            "/api/healthz",
            "/metrics",
            "/readyz",
            "/startupz",
            # Long-lived SSE streams: excluded so a client disconnect doesn't
            # log a bogus multi-hour "slow request" warning.
            "/api/events",
            "/api/logs/stream",
        ],
        log_request_body=False,  # Set to True with caution - can log sensitive data
        log_response_body=False,  # Set to True with caution - can be large
        slow_request_threshold_ms=1000,
    )

    # Configure authentication middleware
    # The middleware will obtain the auth manager from app state at runtime
    app.add_middleware(AuthenticationMiddleware)

    # Add CSRF protection for state-changing operations
    # Only in production mode when HTTPS is enabled
    if not settings.is_development():
        csrf_secret = _resolve_csrf_secret(settings)
        app.add_middleware(
            CSRFProtectionMiddleware,
            secret_key=csrf_secret,
            secure_cookie=not settings.is_development(),
        )

    # Add runtime validation middleware for command-validation operations
    app.add_middleware(
        RuntimeValidationMiddleware, validate_requests=True, validate_responses=False
    )

    # Add rate limiting middleware. SlowAPIMiddleware reads
    # ``app.state.limiter`` on every request (see slowapi/middleware.py:121),
    # so the limiter MUST be attached to app.state before any request is
    # dispatched. We do this here rather than in lifespan startup because
    # the middleware can fire before lifespan completes for some clients
    # (notably Starlette's TestClient when used without lifespan).
    app.state.limiter = limiter
    app.add_middleware(SlowAPIMiddleware)
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)  # type: ignore[attr-defined]

    # Configure security hardening (security headers, session security, etc.)
    configure_security_hardening(app, settings)

    # Register comprehensive exception handlers for the custom exception hierarchy
    # This replaces the previous inline handlers for AccountLockedError and
    # ServiceNotAvailableError with a unified handler covering all custom exceptions.
    from backend.core.exception_handlers import register_exception_handlers

    register_exception_handlers(app)

    # Configure and include routers
    configure_routers(app)

    return app


# Create the FastAPI application
app = create_app()


@app.get("/", response_model=None)
async def root(request: Request) -> FileResponse | dict[str, str]:
    """Root endpoint for health checking."""
    spa_static_dir = getattr(request.app.state, "spa_static_dir", None)
    if spa_static_dir and accepts_html(request):
        index_path = Path(spa_static_dir) / "index.html"
        if index_path.is_file():
            return _spa_file_response(index_path)

    return {"message": "CoachIQ Backend is running", "version": "2.0.0"}


@app.get("/health")
async def health_check(request: Request):
    """
    Human-readable diagnostic endpoint for technicians and simple connectivity tests.

    Always returns 200 OK with system information. For automated health monitoring,
    use /readyz (external monitors) or /healthz (internal orchestration).
    """
    settings = get_settings()

    # Calculate uptime
    uptime_seconds = round(time.time() - SERVER_START_TIME)

    # Get version info
    version = "unknown"
    try:
        version_file = Path(__file__).parent.parent / "VERSION"
        if version_file.exists():
            version = version_file.read_text().strip()
        else:
            version = os.getenv("VERSION", "development")
    except Exception:
        version = "unknown"

    # Get enabled protocols from the protocol manager
    from backend.core.dependencies import get_composition_root

    composition_root = get_composition_root()
    protocol_manager = composition_root.services.protocol_manager

    if protocol_manager:
        # Get enabled protocols with runtime health checks
        enabled_protocols = protocol_manager.get_enabled_protocols(composition_root)
    else:
        # Fallback if protocol manager not available
        enabled_protocols = ["rvc"]  # RVC is always enabled

    return {
        "status": "online",
        "service_name": settings.app_name,
        "version": version,
        "environment": os.getenv("ENVIRONMENT", "development"),
        "uptime_seconds": uptime_seconds,
        "uptime_human": f"{uptime_seconds // 3600}h {(uptime_seconds % 3600) // 60}m {uptime_seconds % 60}s",
        "timestamp": datetime.now(UTC).isoformat(),
        "entity_count": 0,  # Entity count removed - use /api/v1/entities endpoint for entity info
        "can_interfaces": settings.can.interfaces,
        "protocols_enabled": enabled_protocols,
        "hostname": platform.node(),
        "platform": platform.system(),
        "python_version": platform.python_version(),
    }


@app.get(
    "/healthz",
    summary="Liveness probe",
    description="Minimal IETF-compliant liveness probe. Checks only process health, not dependencies. Optimized for <5ms response time.",
)
async def healthz(request: Request) -> Response:
    """
    Minimal liveness probe following Kubernetes patterns.

    Only checks if the process is alive and responsive - no dependency checking.
    Optimized for ultra-fast response time (<5ms target).

    Use /readyz for comprehensive dependency checking.
    Use /startupz for hardware initialization status.
    """
    start_time = time.time()

    try:
        # Minimal liveness checks - only process health
        # 1. Check if we can access basic application state (proves process is alive)
        try:
            _ = request.app.state
            process_alive = True
        except Exception:
            process_alive = False

        # 2. Check if event loop is responsive (basic async health)
        import asyncio

        try:
            # Simple async operation to verify event loop isn't blocked
            await asyncio.sleep(0)
            event_loop_responsive = True
        except Exception:
            event_loop_responsive = False

        # Overall liveness is just: process alive + event loop responsive
        is_alive = process_alive and event_loop_responsive
        ietf_status = "pass" if is_alive else "fail"

        response_time_ms = round((time.time() - start_time) * 1000, 2)

        # Minimal IETF health+json response optimized for speed
        response_data = {
            "status": ietf_status,
            "version": "1",
            "serviceId": "coachiq-liveness",
            "description": "Process alive and responsive" if is_alive else "Process unresponsive",
            "timestamp": datetime.now(UTC).isoformat(),
            "checks": {
                "process": {"status": "pass" if process_alive else "fail"},
                "event_loop": {"status": "pass" if event_loop_responsive else "fail"},
            },
            "response_time_ms": response_time_ms,
        }

        # Only add minimal metadata to keep response small and fast
        response_data["service"] = {
            "name": "coachiq",
            "environment": os.getenv("ENVIRONMENT", "development"),
        }

        # Use appropriate HTTP status code
        status_code = 200 if is_alive else 503

        # Record metrics for monitoring
        record_health_probe(
            endpoint="healthz",
            response_time_ms=response_time_ms,
            status_code=status_code,
            status=ietf_status,
        )

        # Log only on failure or if response is slow (>5ms)
        if not is_alive:
            logger.warning(
                f"Liveness check failed - process_alive: {process_alive}, event_loop: {event_loop_responsive}"
            )
        elif response_time_ms > 5.0:
            logger.warning(f"Liveness check slow - {response_time_ms}ms (target: <5ms)")
        else:
            logger.debug(f"Liveness check passed - {response_time_ms}ms")

        return Response(
            content=json.dumps(response_data),
            status_code=status_code,
            media_type="application/health+json",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    except Exception as e:
        # Even exception handling is minimal for speed
        logger.error(f"Liveness probe error: {e}")
        error_response_time = round((time.time() - start_time) * 1000, 2)

        # Record error metrics
        record_health_probe(
            endpoint="healthz",
            response_time_ms=error_response_time,
            status_code=503,
            status="fail",
            error=str(e),
        )

        error_response = {
            "status": "fail",
            "version": "1",
            "serviceId": "coachiq-liveness",
            "description": "Liveness probe exception",
            "timestamp": datetime.now(UTC).isoformat(),
        }

        return Response(
            content=json.dumps(error_response),
            status_code=503,
            media_type="application/health+json",
        )


@app.get(
    "/startupz",
    summary="Startup probe",
    description="Returns IETF-compliant health status for hardware initialization. Succeeds when CAN transceivers are initialized.",
)
async def startupz(request: Request) -> Response:
    """
    Startup probe for hardware initialization following Kubernetes patterns.

    Focuses specifically on hardware readiness (CAN transceivers) to protect
    against slow initialization in RV-C environments.
    """
    logger.debug("GET /startupz - Startup probe requested")
    start_time = time.time()

    try:
        from backend.core.dependencies import get_composition_root

        services = get_composition_root().services
        can_interface_ready = services.can_interface_service is not None
        can_bus_ready = services.can_bus_service is not None

        # Hardware is considered ready when CAN services are initialized
        # This is the minimum requirement for the application to start receiving traffic
        startup_ready = can_interface_ready and can_bus_ready

        # IETF-compliant status
        ietf_status = "pass" if startup_ready else "fail"

        # Get service version
        version = "unknown"
        try:
            version_file = Path(__file__).parent.parent / "VERSION"
            if version_file.exists():
                version = version_file.read_text().strip()
            else:
                version = os.getenv("VERSION", "development")
        except Exception:
            version = "unknown"

        response_time_ms = round((time.time() - start_time) * 1000, 2)

        # IETF health+json response for startup probe
        response_data = {
            "status": ietf_status,
            "version": "1",
            "releaseId": version,
            "serviceId": "coachiq-startup",
            "description": "Hardware initialization complete"
            if startup_ready
            else "Waiting for CAN transceiver initialization",
            "timestamp": datetime.now(UTC).isoformat(),
            "checks": {
                "can_interface": {"status": "pass" if can_interface_ready else "fail"},
                "can_bus": {"status": "pass" if can_bus_ready else "fail"},
            },
            "response_time_ms": response_time_ms,
        }

        # Add service metadata
        response_data["service"] = {
            "name": "coachiq",
            "version": version,
            "environment": os.getenv("ENVIRONMENT", "development"),
            "hostname": platform.node(),
            "platform": platform.system(),
        }

        # Use appropriate HTTP status code
        status_code = 200 if startup_ready else 503

        # Record metrics for monitoring
        record_health_probe(
            endpoint="startupz",
            response_time_ms=response_time_ms,
            status_code=status_code,
            status=ietf_status,
            details={
                "can_interface_ready": can_interface_ready,
                "can_bus_ready": can_bus_ready,
            },
        )

        logger.info(
            f"Startup probe completed - status: {ietf_status}, "
            f"can_ready: {startup_ready}, "
            f"response_time: {response_time_ms}ms, "
            f"status_code: {status_code}"
        )

        return Response(
            content=json.dumps(response_data),
            status_code=status_code,
            media_type="application/health+json",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    except Exception as e:
        logger.error(f"Error in startup probe: {e}")
        error_response_time = round((time.time() - start_time) * 1000, 2)

        # Record error metrics
        record_health_probe(
            endpoint="startupz",
            response_time_ms=error_response_time,
            status_code=503,
            status="fail",
            error=str(e),
        )

        # Return a minimal failure response even if feature manager fails
        error_response = {
            "status": "fail",
            "version": "1",
            "serviceId": "coachiq-startup",
            "description": f"Startup probe error: {e}",
            "timestamp": datetime.now(UTC).isoformat(),
        }

        return Response(
            content=json.dumps(error_response),
            status_code=503,
            media_type="application/health+json",
        )


@app.get(
    "/readyz",
    summary="Readiness probe",
    description="Returns IETF-compliant comprehensive readiness status with dependency checking. Includes safety-critical monitoring.",
)
async def readyz(request: Request, details: bool = False) -> Response:
    """
    Comprehensive readiness probe following Kubernetes patterns.

    Checks all critical system dependencies and safety requirements.
    Returns 200 only when the service can safely handle traffic.
    """
    logger.debug(f"GET /readyz - Readiness probe requested with details={details}")
    start_time = time.time()

    try:
        # Comprehensive readiness checks
        readiness_checks = {}
        critical_failures = []
        warning_failures = []

        from backend.core.dependencies import get_composition_root

        services = get_composition_root().services
        core_handles = [
            services.settings,
            services.database_manager,
            services.persistence_service,
            services.websocket_manager,
            services.entity_manager_service,
        ]
        healthy_services = sum(service is not None for service in core_handles)
        readiness_checks["composition_root"] = {
            "status": "pass" if healthy_services >= 5 else "fail",
            "details": {"healthy_core_handles": healthy_services, "total_core_handles": 5},
        }
        if healthy_services < 5:
            critical_failures.append("composition_root")

        # 1. Hardware initialization (from startup probe)
        can_interface_ready = False
        can_bus_ready = False
        can_interface_ready = services.can_interface_service is not None
        can_bus_ready = services.can_bus_service is not None
        hardware_ready = can_interface_ready and can_bus_ready
        readiness_checks["hardware_initialization"] = {
            "status": "pass" if hardware_ready else "fail",
            "details": {"can_interface": can_interface_ready, "can_bus": can_bus_ready},
        }
        if not hardware_ready:
            critical_failures.append("hardware_initialization")

        # 2. Core services operational
        entity_manager_ready = services.entity_manager_service is not None
        # app_state_service removed - check repositories instead
        app_state_ready = True  # Now using repositories directly
        websocket_ready = services.websocket_manager is not None
        persistence_ready = services.persistence_service is not None
        database_ready = services.database_manager is not None

        core_services_ready = (
            entity_manager_ready and websocket_ready and persistence_ready and database_ready
        )
        readiness_checks["core_services"] = {
            "status": "pass" if core_services_ready else "fail",
            "details": {
                "entity_manager": entity_manager_ready,
                "websocket": websocket_ready,
                "persistence": persistence_ready,
                "database": database_ready,
            },
        }
        if not core_services_ready:
            critical_failures.append("core_services")

        # 3. Entity discovery (traffic readiness indicator)
        entity_manager = services.entity_manager_service
        entity_count = (
            len(entity_manager.get_entity_ids())
            if entity_manager and hasattr(entity_manager, "get_entity_ids")
            else 0
        )
        entities_discovered = entity_count > 0
        readiness_checks["entity_discovery"] = {
            "status": "pass" if entities_discovered else "fail",
            "details": {"entity_count": entity_count, "discovery_complete": entities_discovered},
        }
        if not entities_discovered:
            warning_failures.append("entity_discovery")

        # 4. Protocol readiness
        # RVC is always enabled in modern architecture
        rvc_ready = True
        protocol_health = {"rvc": True}

        # J1939 is optional and not yet migrated
        j1939_ready = False

        protocols_healthy = all(protocol_health.values())
        readiness_checks["protocol_systems"] = {
            "status": "pass" if protocols_healthy else "fail",
            "details": {
                "rvc_enabled": rvc_ready,
                "j1939_enabled": j1939_ready,
                "protocol_health": protocol_health,
            },
        }
        if not protocols_healthy:
            critical_failures.append("protocol_systems")

        # 5. Safety-critical systems
        command_guardrail_service_ready = services.command_guardrail_service is not None
        auth_ready = services.auth_manager is not None

        safety_systems_ready = command_guardrail_service_ready and auth_ready
        readiness_checks["safety_systems"] = {
            "status": "pass" if safety_systems_ready else "fail",
            "details": {
                "command_guardrail_service": command_guardrail_service_ready,
                "authentication": auth_ready,
            },
        }
        if not safety_systems_ready:
            critical_failures.append("safety_systems")

        # 6. API readiness
        # Domain API v1 is always enabled in modern architecture
        domain_api_ready = True
        entities_api_ready = True
        api_systems_ready = domain_api_ready and entities_api_ready
        readiness_checks["api_systems"] = {
            "status": "pass" if api_systems_ready else "fail",
            "details": {"domain_api_v2": domain_api_ready, "entities_api_v2": entities_api_ready},
        }
        if not api_systems_ready:
            warning_failures.append("api_systems")

        # Overall readiness determination
        # Critical failures prevent readiness, warning failures are noted but don't block
        overall_ready = len(critical_failures) == 0
        ietf_status = "pass" if overall_ready else "fail"

        # Get service version
        version = "unknown"
        try:
            version_file = Path(__file__).parent.parent / "VERSION"
            if version_file.exists():
                version = version_file.read_text().strip()
            else:
                version = os.getenv("VERSION", "development")
        except Exception:
            version = "unknown"

        response_time_ms = round((time.time() - start_time) * 1000, 2)

        # Generate description
        if critical_failures:
            description = f"Service not ready: {len(critical_failures)} critical system(s) failed"
        elif warning_failures:
            description = f"Service ready with warnings: {len(warning_failures)} non-critical system(s) degraded"
        else:
            description = "All systems ready to handle traffic"

        # IETF health+json response for readiness probe
        response_data = {
            "status": ietf_status,
            "version": "1",
            "releaseId": version,
            "serviceId": "coachiq-readiness",
            "description": description,
            "timestamp": datetime.now(UTC).isoformat(),
            "checks": {
                name: {"status": check["status"]} for name, check in readiness_checks.items()
            },
            "response_time_ms": response_time_ms,
        }

        # Add service metadata
        response_data["service"] = {
            "name": "coachiq",
            "version": version,
            "environment": os.getenv("ENVIRONMENT", "development"),
            "hostname": platform.node(),
            "platform": platform.system(),
        }

        # Add failure categorization for safety-aware orchestration
        if critical_failures or warning_failures:
            response_data["issues"] = {"critical": critical_failures, "warning": warning_failures}

        # Add detailed check information if requested
        if details:
            response_data["detailed_checks"] = readiness_checks

            # Add system metrics
            response_data["metrics"] = {
                "entity_count": entity_count,
                "enabled_services": healthy_services,
                "total_services": len(core_handles),
                "critical_systems_healthy": len(critical_failures) == 0,
                "warning_systems_healthy": len(warning_failures) == 0,
            }

        # Use appropriate HTTP status code
        status_code = 200 if overall_ready else 503

        # Record metrics for monitoring
        record_health_probe(
            endpoint="readyz",
            response_time_ms=response_time_ms,
            status_code=status_code,
            status=ietf_status,
            details={
                "entity_count": entity_count,
                "critical_failures": critical_failures,
                "warning_failures": warning_failures,
                "hardware_ready": hardware_ready,
                "core_services_ready": core_services_ready,
                "safety_systems_ready": safety_systems_ready,
            },
        )

        logger.info(
            f"Readiness probe completed - status: {ietf_status}, "
            f"critical_failures: {len(critical_failures)}, "
            f"warning_failures: {len(warning_failures)}, "
            f"entities: {entity_count}, "
            f"response_time: {response_time_ms}ms, "
            f"status_code: {status_code}"
        )

        if critical_failures:
            logger.warning(f"Readiness check failed - critical systems: {critical_failures}")
        elif warning_failures:
            logger.info(f"Readiness check passed with warnings: {warning_failures}")

        return Response(
            content=json.dumps(response_data),
            status_code=status_code,
            media_type="application/health+json",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    except Exception as e:
        logger.error(f"Error in readiness probe: {e}")
        error_response_time = round((time.time() - start_time) * 1000, 2)

        # Record error metrics
        record_health_probe(
            endpoint="readyz",
            response_time_ms=error_response_time,
            status_code=503,
            status="fail",
            error=str(e),
        )

        # Return a minimal failure response
        error_response = {
            "status": "fail",
            "version": "1",
            "serviceId": "coachiq-readiness",
            "description": f"Readiness probe error: {e}",
            "timestamp": datetime.now(UTC).isoformat(),
        }

        return Response(
            content=json.dumps(error_response),
            status_code=503,
            media_type="application/health+json",
        )


@app.get(
    "/metrics",
    summary="Prometheus metrics",
    description="Returns Prometheus-format metrics for monitoring.",
)
def metrics() -> Response:
    """Prometheus metrics endpoint."""
    logger.debug("GET /metrics - Prometheus metrics requested")
    data = generate_latest()
    logger.debug(f"Prometheus metrics generated - {len(data)} bytes")
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)


@app.get(
    "/health/monitoring",
    summary="Health probe monitoring",
    description="Returns comprehensive monitoring data for health probe performance and reliability.",
)
async def health_monitoring(request: Request) -> JSONResponse:
    """
    Health probe monitoring endpoint.

    Provides detailed metrics about health endpoint performance, success rates,
    and alerting information for production monitoring.
    """
    logger.debug("GET /health/monitoring - Health monitoring requested")

    try:
        monitoring_summary = get_health_monitoring_summary()

        return JSONResponse(
            status_code=200,
            content={
                "monitoring_summary": monitoring_summary,
                "timestamp": datetime.now(UTC).isoformat(),
                "description": "Health probe monitoring data",
            },
        )

    except Exception as e:
        logger.error(f"Error in health monitoring endpoint: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "error": "monitoring_error",
                "message": f"Failed to retrieve monitoring data: {e}",
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )


configure_spa_fallback(app)


def main():
    """
    Entry point kept for ``python -m backend.main`` compatibility.

    Referenced by deployment/health-probes.txt. Delegates to the canonical
    server entry point in ``backend.cli``.
    """
    # Imported inside the function: backend.cli imports uvicorn, which loads
    # "backend.main:app" by string only at runtime, so a top-level import here
    # would be wasteful and circular-ish.
    from backend.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
