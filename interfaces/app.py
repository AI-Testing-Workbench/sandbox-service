"""
REST API 应用装配（v4 §14）。

- 错误映射（T8.3）：400（参数非法/未配置默认镜像，含 Pydantic 校验）、404、409、500、502。
- 文档访问控制（T8.4）：`/docs`、`/redoc`、`/openapi.json` 需 Basic 登录
  （凭据来自 `TA_SS_REST_API_USERNAME` / `TA_SS_REST_API_PASSWORD`）；REST 业务端点不认证。
- 底层错误 MUST 写日志（v4 §14.10），对外只返回合理摘要。
"""

from __future__ import annotations

import base64
import asyncio
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from config import settings
from application.runtime_cache import runtime_cache
from application.runtime_snapshot import RuntimeSnapshotStore
from application.waiting_queue import waiting_queue
from domain.errors import AppError
from infra.db import dispose_db, init_db, session_scope
from infra.repositories import ContainerRepository
from interfaces.admin.containers import router as admin_container_router
from interfaces.admin.images import router as admin_image_router
from interfaces.admin.maintenance import router as admin_maintenance_router
from interfaces.admin.state import router as admin_state_router
from interfaces.admin.users import router as admin_user_router
from interfaces.data import router as data_router
from interfaces.git import router as git_router
from interfaces.robot import router as robot_router
from interfaces.user.containers import router as user_container_router
from interfaces.user.users import router as user_user_router
from interfaces.volume import router as volume_router
from scheduler.lifecycle import compensate, run_loop, run_waiting_queue_loop

logger = logging.getLogger(__name__)

__all__ = [
    "create_app",
    "mark_app_stopping",
]

_DOC_PATHS = {"/docs", "/redoc", "/openapi.json"}
_INTERNAL_REFERENCE_PATTERN = re.compile(
    r"\s*(?:v4\s*§\s*[\w./~、-]+|变更\s*#\s*\d+)"
)
_OPENAPI_PROPERTY_ORDERS = {
    "AdminCreateContainerRequest": (
        "user_id",
        "image",
        "from",
        "replace",
        "type",
        "gitee_user",
        "gitee_repository",
        "gitee_branch",
        "gitee_url",
        "authorize_general_account",
        "auto_test_id",
        "source_business_id",
        "task_type",
        "expiration_hours",
        "cpu",
        "memory",
        "cpu_r",
        "memory_r",
        "skip_git",
        "enable_testagent_auto_start",
    ),
    "AdminContainerResponse": (
        "service_id",
        "image",
        "type",
        "novnc_url",
        "status",
        "endpoint",
        "started_at",
        "expires_at",
        "renew_count",
        "api_url",
        "api_token",
        "file_share_url",
        "auto_test_id",
        "source_business_id",
        "task_type",
        "cpu_usage",
        "memory_usage",
        "container_id",
        "user_id",
        "gitee_user",
        "gitee_repository",
        "gitee_branch",
        "gitee_url",
        "git_fin_status",
        "created_at",
        "expiration_hours",
        "authorize_general_account",
        "deleted_at",
        "business_deleted",
    ),
    "CreateContainerRequest": (
        "user_id",
        "type",
        "from",
        "gitee_user",
        "gitee_repository",
        "gitee_branch",
        "gitee_url",
        "authorize_general_account",
        "auto_test_id",
        "source_business_id",
        "task_type",
        "skip_git",
        "enable_testagent_auto_start",
    ),
    "ContainerStatusResponse": (
        "service_id",
        "type",
        "novnc_url",
        "status",
        "endpoint",
        "started_at",
        "expires_at",
        "renew_count",
        "api_url",
        "api_token",
        "file_share_url",
        "auto_test_id",
        "source_business_id",
        "task_type",
        "cpu_usage",
        "memory_usage",
        "gitee_user",
        "gitee_repository",
        "gitee_url",
        "gitee_branch",
        "git_fin_status",
    ),
    "MaintenanceCreateRequest": (
        "type",
        "enabled",
        "template",
        "scope",
        "announcement",
    ),
    "MaintenanceUpdateRequest": (
        "type",
        "enabled",
        "template",
        "scope",
        "announcement",
    ),
    "MaintenanceResponse": (
        "id",
        "type",
        "enabled",
        "template",
        "scope",
        "announcement",
    ),
}


@dataclass
class _ReadinessState:
    phase: str = "starting"
    blocker: str | None = None


def mark_app_stopping(app: Any) -> None:
    """Reject new HTTP work before the server begins its graceful shutdown."""
    readiness = getattr(getattr(app, "state", None), "readiness", None)
    if isinstance(readiness, _ReadinessState):
        readiness.phase = "stopping"


def _startup_is_active(app: FastAPI) -> bool:
    return app.state.readiness.phase == "starting"


async def _read_container_rows() -> tuple[list[Any], int]:
    async with session_scope() as session:
        rows = await ContainerRepository(session).list_all()
    active_rows = [row for row in rows if row.deleted_at is None]
    return active_rows, len(rows) - len(active_rows)


async def _initialize_service(app: FastAPI) -> None:
    readiness: _ReadinessState = app.state.readiness
    startup_started = time.monotonic()
    stage = "test_volume"
    try:
        if settings.deployment_env == "test" and settings.filebrowser_enabled:
            from application.container import get_filebrowser_client
            from application.volume_storage import ensure_test_root_directory

            phase_started = time.monotonic()
            logger.info("启动阶段开始: test_volume_root")
            await asyncio.to_thread(
                ensure_test_root_directory,
                get_filebrowser_client(),
            )
            logger.info(
                "启动阶段完成: test_volume_root elapsed_ms=%.1f",
                (time.monotonic() - phase_started) * 1000,
            )
        if not _startup_is_active(app):
            return

        stage = "sqlite_migrations"
        logger.info("启动阶段开始: sqlite_migrations")
        phase_started = time.monotonic()
        await init_db()
        app.state.database_initialized = True
        from application.maintenance import initialize_maintenance

        await initialize_maintenance()
        logger.info(
            "启动阶段完成: sqlite_migrations elapsed_ms=%.1f",
            (time.monotonic() - phase_started) * 1000,
        )
        if not _startup_is_active(app):
            return

        stage = "snapshot_reconciliation"
        phase_started = time.monotonic()
        active_rows, business_deleted_count = await _read_container_rows()
        snapshot_store: RuntimeSnapshotStore = app.state.runtime_snapshot_store
        snapshot_report = await asyncio.to_thread(
            snapshot_store.restore,
            active_rows,
            waiting_queue,
        )
        logger.info(
            "启动快照对账: instance=%s active=%d business_deleted=%d found=%s "
            "valid=%s restored=%d discarded=%d stale_fields=%d reason=%s elapsed_ms=%.1f",
            settings.deployment_env,
            len(active_rows),
            business_deleted_count,
            snapshot_report.found,
            snapshot_report.valid,
            snapshot_report.restored,
            snapshot_report.discarded,
            snapshot_report.stale_fields,
            snapshot_report.reason or "none",
            (time.monotonic() - phase_started) * 1000,
        )
        if snapshot_report.reason == "consume_failed":
            logger.error("运行快照无法安全移走或删除，本次未导入快照数据")
        if not _startup_is_active(app):
            return

        stage = "scheduler_compensation_and_refresh"
        phase_started = time.monotonic()
        logger.info(
            "启动阶段开始: scheduler_compensation_and_refresh candidates=%d",
            len(active_rows),
        )
        completed_actions = await compensate(startup=True)
        logger.info(
            "启动阶段完成: scheduler_compensation_and_refresh candidates=%d "
            "lifecycle_actions=%d elapsed_ms=%.1f",
            len(active_rows),
            len(completed_actions),
            (time.monotonic() - phase_started) * 1000,
        )

        if not _startup_is_active(app):
            return
        stage = "scheduler_start"
        scheduler_task = asyncio.create_task(
            run_loop(startup_already_compensated=True),
            name="sandbox-scheduler",
        )
        app.state.scheduler_task = scheduler_task
        waiting_queue_task = asyncio.create_task(
            run_waiting_queue_loop(),
            name="container-waiting-queue",
        )
        app.state.waiting_queue_task = waiting_queue_task
        readiness.blocker = None
        readiness.phase = "ready"
        logger.info(
            "服务就绪: phase=READY elapsed_ms=%.1f blocker=none",
            (time.monotonic() - startup_started) * 1000,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 Necessary startup failures keep all HTTP paths unavailable.
        readiness.blocker = f"{stage}:{type(exc).__name__}"
        readiness.phase = "failed"
        logger.exception(
            "服务启动受阻: stage=%s blocker=%s elapsed_ms=%.1f",
            stage,
            readiness.blocker,
            (time.monotonic() - startup_started) * 1000,
        )


async def _shutdown_service(app: FastAPI) -> None:
    mark_app_stopping(app)
    initialization_task: asyncio.Task[None] | None = app.state.initialization_task
    if initialization_task is not None:
        # Complete SQLite migrations and startup refreshes before closing their resources.
        if not initialization_task.done():
            await asyncio.gather(initialization_task, return_exceptions=True)

    scheduler_task: asyncio.Task[None] | None = app.state.scheduler_task
    if scheduler_task is not None and not scheduler_task.done():
        scheduler_task.cancel()
        result = await asyncio.gather(scheduler_task, return_exceptions=True)
        if result and isinstance(result[0], Exception):
            logger.error("Scheduler 停止异常: %s", type(result[0]).__name__)

    waiting_queue_task: asyncio.Task[None] | None = app.state.waiting_queue_task
    if waiting_queue_task is not None and not waiting_queue_task.done():
        waiting_queue_task.cancel()
        result = await asyncio.gather(waiting_queue_task, return_exceptions=True)
        if result and isinstance(result[0], Exception):
            logger.error("创建等待队列调度停止异常: %s", type(result[0]).__name__)

    # noinspection broad-exception
    try:
        await runtime_cache.cancel_pending_refreshes()
    except Exception:  # noqa: BLE001
        logger.exception("关闭运行状态刷新任务失败")
    # noinspection broad-exception
    try:
        from application.container import close_cached_clients

        close_cached_clients()
    except Exception:  # noqa: BLE001
        logger.exception("释放 OpenSandbox/FileBrowser 客户端失败")

    # noinspection broad-exception
    try:
        if app.state.database_initialized:
            active_rows, _ = await _read_container_rows()
            snapshot_store: RuntimeSnapshotStore = app.state.runtime_snapshot_store
            entry_count = await asyncio.to_thread(
                snapshot_store.save,
                active_rows,
                waiting_queue.export_snapshot(),
            )
            logger.info(
                "停机运行快照保存完成: instance=%s entries=%d",
                settings.deployment_env,
                entry_count,
            )
    except Exception:  # noqa: BLE001 Preserve the last complete snapshot on failure.
        logger.exception("停机运行快照保存失败；保留上一次完整快照")
    finally:
        # noinspection broad-exception
        try:
            await dispose_db()
        except Exception:  # noqa: BLE001
            logger.exception("关闭 SQLite 连接池失败")


def create_app() -> FastAPI:
    """构建 FastAPI 应用（REST 业务端点 + 错误映射 + 文档登录保护）。"""
    @asynccontextmanager
    async def lifespan(apps: FastAPI):
        apps.state.readiness.phase = "starting"
        apps.state.readiness.blocker = None
        apps.state.initialization_task = None
        apps.state.scheduler_task = None
        apps.state.waiting_queue_task = None
        apps.state.database_initialized = False
        initialization_task = asyncio.create_task(
            _initialize_service(apps),
            name="service-initialization",
        )
        apps.state.initialization_task = initialization_task
        try:
            yield
        finally:
            await _shutdown_service(apps)

    app = FastAPI(
        title="TestAgent Cloud 云端沙箱",
        version="1.6.0",
        lifespan=lifespan,
    )
    app.state.readiness = _ReadinessState()
    app.state.initialization_task = None
    app.state.scheduler_task = None
    app.state.waiting_queue_task = None
    app.state.database_initialized = False
    app.state.runtime_snapshot_store = RuntimeSnapshotStore(settings.deployment_env)
    app.include_router(user_container_router)
    app.include_router(user_user_router)
    app.include_router(admin_image_router)
    app.include_router(admin_user_router)
    app.include_router(admin_container_router)
    app.include_router(admin_state_router)
    app.include_router(volume_router)
    app.include_router(data_router)
    app.include_router(admin_maintenance_router)
    app.include_router(git_router)
    app.include_router(robot_router)

    @app.exception_handler(AppError)
    async def _app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        # 底层错误已在 infra/application 层记录；此处记录请求上下文与业务码
        if exc.http_status >= 500:
            logger.error(
                "REST %s %s -> HTTP %s [%s] %s",
                request.method, request.url.path, exc.http_status, exc.code, exc.message,
            )
        else:
            logger.warning(
                "REST %s %s -> HTTP %s [%s] %s",
                request.method, request.url.path, exc.http_status, exc.code, exc.message,
            )
        return JSONResponse(
            status_code=exc.http_status,
            content=_app_error_content(exc),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        logger.warning(
            "REST 参数校验失败 %s %s: %s",
            request.method,
            request.url.path,
            [
                {"loc": error.get("loc"), "type": error.get("type")}
                for error in exc.errors()
            ],
        )
        return JSONResponse(
            status_code=400,
            content={"code": "invalid_argument", "message": "请求参数非法"},
        )

    @app.exception_handler(Exception)
    async def _internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
        _ = exc
        logger.exception("REST 内部错误: %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"code": "internal_error", "message": "服务内部错误"},
        )

    @app.middleware("http")
    async def _docs_auth(request: Request, call_next):
        if request.url.path in _DOC_PATHS and not _authorized(request):
            return JSONResponse(
                status_code=401,
                content={"code": "unauthorized", "message": "未认证"},
                headers={"WWW-Authenticate": 'Basic realm="docs"'},
            )
        return await call_next(request)

    @app.middleware("http")
    async def _readiness_gate(request: Request, call_next):
        readiness: _ReadinessState = app.state.readiness
        if readiness.phase != "ready":
            if readiness.phase == "starting":
                message = "服务初始化中"
            elif readiness.phase == "stopping":
                message = "服务正在关闭"
            else:
                message = "服务初始化失败"
            return JSONResponse(
                status_code=503,
                content={"code": "service_unavailable", "message": message},
                headers={"Retry-After": "1"},
            )
        return await call_next(request)

    @app.middleware("http")
    async def _server_header(request: Request, call_next):
        response = await call_next(request)
        response.headers["server"] = "testagent-cloud"
        return response

    def _custom_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            routes=app.routes,
        )
        # RequestValidationError is deliberately mapped to HTTP 400 by the
        # application handler; remove FastAPI's generated 422 contract.
        for path_item in schema.get("paths", {}).values():
            for operation in path_item.values():
                if isinstance(operation, dict):
                    operation.get("responses", {}).pop("422", None)
        _remove_internal_references(schema)
        _apply_openapi_property_orders(schema)
        app.openapi_schema = schema
        return schema

    app.openapi = _custom_openapi  # type: ignore[method-assign]

    return app


def _authorized(request: Request) -> bool:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    # noinspection broad-exception
    try:
        decoded = base64.b64decode(header[6:]).decode("utf-8")
        username, _, password = decoded.partition(":")
    except Exception:  # noqa: BLE001
        return False
    return secrets.compare_digest(username, settings.rest_api_username) and secrets.compare_digest(
        password, settings.rest_api_password
    )


def _app_error_content(exc: AppError) -> dict[str, str]:
    """构造统一错误响应；码云凭证 409 可额外携带详细状态。"""
    content = {"code": exc.code, "message": exc.message}
    git_status = getattr(exc, "git_status", None)
    if isinstance(git_status, str):
        content["git_status"] = git_status
    return content


def _remove_internal_references(value: object) -> None:
    """移除公开 OpenAPI 文档中的内部规范章节和变更编号。"""
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if isinstance(item, str):
                value[key] = _INTERNAL_REFERENCE_PATTERN.sub("", item)
            else:
                _remove_internal_references(item)
    elif isinstance(value, list):
        for item in value:
            _remove_internal_references(item)


def _apply_openapi_property_orders(schema: dict[str, Any]) -> None:
    schemas = schema["components"]["schemas"]
    for schema_name, field_order in _OPENAPI_PROPERTY_ORDERS.items():
        properties = schemas[schema_name]["properties"]
        if set(properties) != set(field_order):
            raise RuntimeError(f"OpenAPI field set changed for {schema_name}")
        schemas[schema_name]["properties"] = {
            field_name: properties[field_name] for field_name in field_order
        }
