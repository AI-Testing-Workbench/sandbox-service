"""
Best-effort service-volume copy for source-based container creation.
"""

from __future__ import annotations

import logging

from application.volume_paths import VolumePathPlan
from application.volume_storage import prepare_volume_directories
from infra.filebrowser import (
    FileBrowserClient,
    FileBrowserCopyFailureKind,
    FileBrowserCopyRequestItem,
    FileBrowserNotFoundError,
)

logger = logging.getLogger(__name__)

__all__ = [
    "copy_service_volumes_best_effort",
    "restore_volume_directories_best_effort",
]


def copy_service_volumes_best_effort(
    client: FileBrowserClient,
    source: VolumePathPlan,
    target: VolumePathPlan,
) -> bool:
    """Copy each configured mount tree, recovering empty targets after failure."""
    source_manifest = tuple(
        (mount.mount_path, mount.resource_type) for mount in source.mount_paths
    )
    target_manifest = tuple(
        (mount.mount_path, mount.resource_type) for mount in target.mount_paths
    )
    if source_manifest != target_manifest:
        raise ValueError("来源和目标的挂载清单不一致")

    resources = [
        (source_mount.filebrowser_path, target_mount.filebrowser_path)
        for source_mount, target_mount in zip(source.mount_paths, target.mount_paths)
    ]
    mount_paths_by_resource = {
        (source_mount.filebrowser_path, target_mount.filebrowser_path): source_mount.mount_path
        for source_mount, target_mount in zip(source.mount_paths, target.mount_paths)
    }
    try:
        result = client.copy_resources(resources)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "FileBrowser 来源卷复制失败，继续创建并恢复目标挂载目录: error=%s",
            type(exc).__name__,
        )
        _reset_target_directories(client, target)
        return False

    def mount_path_for(request: FileBrowserCopyRequestItem) -> str:
        return mount_paths_by_resource.get(
            (request.from_path, request.to_path),
            "<unknown>",
        )

    skipped = [
        item
        for item in result.failed
        if item.kind == FileBrowserCopyFailureKind.SOURCE_MISSING
    ]
    failures = [
        item
        for item in result.failed
        if item.kind != FileBrowserCopyFailureKind.SOURCE_MISSING
    ]
    succeeded_mounts = [mount_path_for(item.request) for item in result.succeeded]
    skipped_mounts = [mount_path_for(item.request) for item in skipped]
    failed_mounts = [
        f"{mount_path_for(item.request)}: {item.error}" for item in failures
    ]
    logger.info(
        "FileBrowser 来源卷复制结果: 成功=%s[%s], 源缺失跳过=%s[%s], 真实失败=%s[%s]",
        len(result.succeeded),
        ",".join(succeeded_mounts) or "-",
        len(skipped),
        ",".join(skipped_mounts) or "-",
        len(failures),
        "; ".join(failed_mounts) or "-",
    )
    if failures:
        _reset_target_directories(client, target)
        return False
    return True


def _reset_target_directories(client: FileBrowserClient, target: VolumePathPlan) -> None:
    """Remove partial target data and recreate mount directories if possible."""
    removed = False
    try:
        removed = client.delete_resource(target.service_path)
        if not removed:
            logger.error("FileBrowser 复制目标清理未成功: %s", target.service_path)
    except FileBrowserNotFoundError:
        removed = True
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "FileBrowser 复制目标清理失败: path=%s, error=%s",
            target.service_path,
            type(exc).__name__,
        )

    if removed:
        try:
            prepare_volume_directories(client, target)
            return
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "FileBrowser 复制失败后恢复空目标目录失败: path=%s, error=%s",
                target.service_path,
                type(exc).__name__,
            )

    # If the service-root delete failed, clear only target mount leaves before
    # restoring their configured empty resource types.
    uncleared_mounts: set[str] = set()
    for mount in target.mount_paths:
        try:
            client.get_resource(mount.filebrowser_path)
        except FileBrowserNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "FileBrowser 复制失败后查询目标挂载资源失败: path=%s, error=%s",
                mount.filebrowser_path,
                type(exc).__name__,
            )
            uncleared_mounts.add(mount.filebrowser_path)
            continue
        try:
            if not client.delete_resource(mount.filebrowser_path):
                uncleared_mounts.add(mount.filebrowser_path)
                logger.error(
                    "FileBrowser 复制目标挂载资源清理未成功: %s",
                    mount.filebrowser_path,
                )
        except FileBrowserNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            uncleared_mounts.add(mount.filebrowser_path)
            logger.error(
                "FileBrowser 复制目标挂载资源清理失败: path=%s, error=%s",
                mount.filebrowser_path,
                type(exc).__name__,
            )

    # Ensure each target parent and mount leaf has the configured type where
    # possible, without ever touching the source service path.
    for path in target.directory_paths:
        try:
            resource = client.get_resource(path)
        except FileBrowserNotFoundError:
            try:
                client.create_directory(path)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "FileBrowser 复制失败后创建目标目录失败: path=%s, error=%s",
                    path,
                    type(exc).__name__,
                )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "FileBrowser 复制失败后查询目标目录失败: path=%s, error=%s",
                path,
                type(exc).__name__,
            )
        else:
            if not resource.is_directory:
                logger.error("FileBrowser 复制目标路径不是目录: %s", path)

    for mount in target.mount_paths:
        if mount.resource_type != "file":
            continue
        if mount.filebrowser_path in uncleared_mounts:
            continue
        try:
            client.get_resource(mount.filebrowser_path)
        except FileBrowserNotFoundError:
            try:
                client.create_file(mount.filebrowser_path)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "FileBrowser 复制失败后创建目标文件失败: path=%s, error=%s",
                    mount.filebrowser_path,
                    type(exc).__name__,
                )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "FileBrowser 复制失败后查询目标文件失败: path=%s, error=%s",
                mount.filebrowser_path,
                type(exc).__name__,
            )
        else:
            logger.error("FileBrowser 复制目标文件叶节点仍然存在: %s", mount.filebrowser_path)


def restore_volume_directories_best_effort(
    client: FileBrowserClient,
    target: VolumePathPlan,
) -> None:
    """Reset a target after source-path planning failed, without blocking create."""
    _reset_target_directories(client, target)
