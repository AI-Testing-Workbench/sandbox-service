"""
表定义（v4 §6.2）：`containers`、`history`、`settings`、`whitelist_users`、
`admin_users`、`git_credentials`；另含由迁移维护的 `schema_version` 元数据表。

注：`containers` 表不设唯一约束；模式/数量限制在应用层（application）校验，
以便白名单用户跳过约束（变更 #3）。
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

__all__ = [
    "Base",
    "Container",
    "SettingsRow",
    "WhitelistUserRow",
    "AdminUserRow",
    "GitCredentialRow",
    "GiteeUrlHistoryRow",
    "HistoryRow",
    "MaintenanceRow",
    "SchemaVersionRow",
]


class Base(DeclarativeBase):
    """ORM 模型基类。"""


class Container(Base):
    """`containers` 容器业务数据（含码云仓库地址）。"""

    __tablename__ = "containers"
    __table_args__ = (
        CheckConstraint(
            "git_fin_status IS NULL OR git_fin_status IN "
            "('initialized', 'failed_timeout', 'failed_max_attempts', "
            "'failed_unexpected_state', 'failed_git', 'failed_service', "
            "'failed_container', 'failed_initialize', 'failed_user_cancelled')",
            name="ck_containers_git_fin_status",
        ),
        Index("ux_containers_service_id", "service_id", unique=True),
    )

    container_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    service_id: Mapped[str] = mapped_column(Text, nullable=False)
    container_type: Mapped[str] = mapped_column(
        String(32),
        default="testagent_cloud",
        server_default="testagent_cloud",
    )
    image: Mapped[str] = mapped_column(String(512))

    user_id: Mapped[str] = mapped_column(String(128))
    gitee_user: Mapped[str] = mapped_column(String(128))
    gitee_repository: Mapped[str] = mapped_column(String(128))
    gitee_branch: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    gitee_url: Mapped[str] = mapped_column(String(512), default="")
    authorize_general_account: Mapped[bool] = mapped_column(Boolean)
    git_fin_status: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    auto_test_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_business_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    task_type: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    created_at: Mapped[str] = mapped_column(String(32))
    expiration_hours: Mapped[int] = mapped_column(Integer)
    renew_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    deleted_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    stop_at: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    api_token: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    file_share_key: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default="",
    )


class HistoryRow(Base):
    """`history` 容器表行生命周期记录。"""

    __tablename__ = "history"

    service_id: Mapped[str] = mapped_column(Text, primary_key=True)
    container_type: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    gitee_user: Mapped[str] = mapped_column(String(128), nullable=False)
    gitee_repository: Mapped[str] = mapped_column(String(128), nullable=False)
    gitee_branch: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    gitee_url: Mapped[str] = mapped_column(String(512), nullable=False)
    authorize_general_account: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_time: Mapped[str] = mapped_column(String(32), nullable=False)
    deleted_time: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class GitCredentialRow(Base):
    """`git_credentials` 用户级码云密码凭证（密码列保存密文）。"""

    __tablename__ = "git_credentials"
    __table_args__ = (
        CheckConstraint(
            "type = 'password'",
            name="ck_git_credentials_type_password",
        ),
    )

    # 字段顺序遵循 `work/Git 凭证设计报告.md` §2.1 的数据库合同。
    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    git_username: Mapped[str] = mapped_column(Text, nullable=False)
    git_email: Mapped[str] = mapped_column(Text, nullable=False)
    git_password: Mapped[str] = mapped_column(Text, nullable=False)


class GiteeUrlHistoryRow(Base):
    """按用户记录最近使用的码云仓库地址与分支。"""

    __tablename__ = "gitee_url_history"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "gitee_url",
            "gitee_branch",
            name="uq_gitee_url_history_user_url_branch",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    gitee_url: Mapped[str] = mapped_column(Text, nullable=False)
    gitee_branch: Mapped[str] = mapped_column(Text, nullable=False, default="")


class SettingsRow(Base):
    """`settings` 配置表（v4 §6.2.2）。"""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String)


class WhitelistUserRow(Base):
    """`whitelist_users` 白名单用户表（v4 §6.2.3）。"""

    __tablename__ = "whitelist_users"
    __table_args__ = (
        CheckConstraint(
            "container_limit >= 0",
            name="ck_whitelist_users_container_limit_nonnegative",
        ),
    )

    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    container_limit: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        server_default="3",
    )


class AdminUserRow(Base):
    """`admin_users` 管理员清单表（变更 #13）。"""

    __tablename__ = "admin_users"

    #: 管理员用户 ID；管理员清单不参与鉴权或其他业务逻辑
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)


class MaintenanceRow(Base):
    """`maintenance` 时段维护规则。"""

    __tablename__ = "maintenance"
    __table_args__ = {"sqlite_autoincrement": True}

    maintenance_id: Mapped[int] = mapped_column("id", Integer, primary_key=True, autoincrement=True)
    maintenance_type: Mapped[str] = mapped_column("type", Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    template: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[int] = mapped_column(Integer, nullable=False)
    announcement: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )


class SchemaVersionRow(Base):
    """数据库架构版本元数据；仅允许一条版本记录。"""

    __tablename__ = "schema_version"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_schema_version_single_row"),
        CheckConstraint("version >= 1", name="ck_schema_version_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
