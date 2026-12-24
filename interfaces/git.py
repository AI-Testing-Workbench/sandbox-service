"""
Git 初始化与凭证 API 合同（C53.8）。

本模块定义请求/响应 Schema、路径和请求头依赖；业务处理委托给 application 层服务。
响应模型不包含 `service_id` 或 `container_id`。
"""

from __future__ import annotations

from typing import Any, Annotated, Literal, cast

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field

from application import git_api as git_service
from application.git_credentials import GitCredential
from domain.models import GitStatus
from interfaces.auth import get_operator_user_id
from interfaces.common import ErrorResponse, api_responses

__all__ = [
    "GitStateResponse",
    "GitStateV2Response",
    "GitReportRequest",
    "GitReportResponse",
    "GitCredentialSubmitRequest",
    "GitCredentialResponse",
    "GitCredentialConflictResponse",
    "router",
]


class GitStateResponse(BaseModel):
    """Git 详细初始化状态"""

    git_status: GitStatus = Field(description="Git 初始化详细状态")


class GitStateV2Response(BaseModel):
    """Git V2 详细初始化状态"""

    git_status: GitStatus | Literal["legacy_clone"] = Field(
        description="Git V2 初始化详细状态"
    )


class GitReportRequest(BaseModel):
    """Git 中间或最终状态上报请求"""

    model_config = ConfigDict(extra="forbid")

    git_status: GitStatus = Field(description="Git 初始化详细状态或最终状态")


class GitReportResponse(BaseModel):
    """状态上报成功响应"""

    git_status: GitStatus = Field(description="已接受的 Git 状态")


class GitCredentialSubmitRequest(BaseModel):
    """password 类型码云凭证提交请求"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["password"] = Field(description="凭证类型")
    git_username: str = Field(min_length=1, description="码云用户名")
    git_email: str = Field(description="码云邮箱 (可选)")
    git_password: str = Field(description="码云密码；空值由业务层解释为取消")
    persist: bool = Field(description="是否写入数据库")


class GitCredentialResponse(BaseModel):
    """授权凭证领取响应"""

    type: Literal["password"] = Field(description="凭证类型")
    git_username: str = Field(description="码云用户名")
    git_email: str = Field(description="码云邮箱")
    git_password: str = Field(description="解密后的码云密码")


class GitCredentialConflictResponse(BaseModel):
    """凭证尚未可用或流程已失败时的 409 响应"""

    git_status: GitStatus = Field(description="当前 Git 详细状态")
    code: str = Field(description="错误码")
    message: str = Field(description="错误信息")


OperatorUserId = Annotated[str | None, Depends(get_operator_user_id)]

_GIT_ROUTER_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse, "description": "用户被禁止"}
}
_GIT_CREDENTIAL_RESPONSES: dict[int | str, dict[str, Any]] = {
    **api_responses("成功", 200, 401, 404, 409),
    409: {
        "model": GitCredentialConflictResponse,
        "description": "凭证等待或 Git 初始化失败",
    },
}

router = APIRouter(
    prefix="/git",
    tags=["码云凭证 API"],
    responses=_GIT_ROUTER_RESPONSES,
)


@router.get(
    "/{service_id}/state",
    response_model=GitStateResponse,
    responses=api_responses("成功", 200, 401, 404, 409),
    deprecated=True,
)
async def get_git_state(
    service_id: str,
    operator_user_id: OperatorUserId,
    clone_protocol: Annotated[
        str | None,
        Header(alias="X-Clone-Protocol", examples=["1"]),
    ] = None,
) -> GitStateResponse:
    """获取 Git 详细状态。"""
    _ = clone_protocol
    return GitStateResponse(
        git_status=await git_service.get_git_state(
            service_id,
            operator_user_id,
            protocol=1,
        )
    )


@router.post(
    "/{service_id}/report",
    response_model=GitReportResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 401, 404, 409, 502),
    deprecated=True,
)
async def report_git_state(
    service_id: str,
    request: GitReportRequest,
    operator_user_id: OperatorUserId,
    clone_protocol: Annotated[
        str | None,
        Header(alias="X-Clone-Protocol", examples=["1"]),
    ] = None,
) -> GitReportResponse:
    """统一接收 Git 中间状态和最终状态。"""
    _ = clone_protocol
    return GitReportResponse(
        git_status=await git_service.report_git_status(
            service_id,
            operator_user_id,
            request.git_status,
            protocol=1,
        )
    )


@router.get(
    "/v2/{service_id}/state",
    response_model=GitStateV2Response,
    responses=api_responses("成功", 200, 400, 401, 404, 409),
)
async def get_git_state_v2(
    service_id: str,
    operator_user_id: OperatorUserId,
    clone_protocol: Annotated[
        Literal["2", "3"],
        Header(alias="X-Clone-Protocol", examples=["2", "3"]),
    ],
) -> GitStateV2Response:
    """获取 Git V2 详细状态。"""
    return GitStateV2Response(
        git_status=await git_service.get_git_state(
            service_id,
            operator_user_id,
            protocol=cast(Literal[2, 3], int(clone_protocol)),
        )
    )


@router.post(
    "/v2/{service_id}/report",
    response_model=GitReportResponse,
    status_code=200,
    responses=api_responses("成功", 200, 400, 401, 404, 409, 502),
)
async def report_git_state_v2(
    service_id: str,
    request: GitReportRequest,
    operator_user_id: OperatorUserId,
    clone_protocol: Annotated[
        Literal["2", "3"],
        Header(alias="X-Clone-Protocol", examples=["2", "3"]),
    ],
) -> GitReportResponse:
    """接收 Git V2 详细状态。"""
    return GitReportResponse(
        git_status=await git_service.report_git_status(
            service_id,
            operator_user_id,
            request.git_status,
            protocol=cast(Literal[2, 3], int(clone_protocol)),
        )
    )


@router.get(
    "/{service_id}/credential",
    response_model=GitCredentialResponse,
    responses=_GIT_CREDENTIAL_RESPONSES,
)
async def get_git_credential(
    service_id: str,
    operator_user_id: OperatorUserId,
    response: Response,
) -> GitCredentialResponse:
    """领取当前授权资源的码云凭证。"""
    credential = await git_service.get_git_credential(service_id, operator_user_id)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return GitCredentialResponse(
        type=cast(Literal["password"], credential.type),
        git_username=credential.git_username,
        git_email=credential.git_email,
        git_password=credential.git_password,
    )


@router.post(
    "/{service_id}/credential",
    status_code=204,
    response_model=None,
    responses=api_responses("成功 (无内容)", 204, 400, 401, 404, 409, 502),
)
async def submit_git_credential(
    service_id: str,
    request: GitCredentialSubmitRequest,
    operator_user_id: OperatorUserId,
) -> Response:
    """提交码云凭证；响应不返回密码。"""
    await git_service.submit_git_credential(
        service_id,
        operator_user_id,
        credential=GitCredential(
            type=request.type,
            git_username=request.git_username,
            git_email=request.git_email,
            git_password=request.git_password,
        ),
        persist=request.persist,
    )
    return Response(status_code=204)
