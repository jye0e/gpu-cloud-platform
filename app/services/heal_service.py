"""
故障自愈
- DB=RUNNING 但容器 exited 的服务：窗口期内自动重启（计数落库），超限保持 ERROR 并告警
- 不可达节点上的 active 服务由 node_service.mark_stale_nodes 标记 ERROR（不自动疏散，避免脑裂误处置）
"""

from datetime import timedelta

from sqlalchemy import select

from app.config import settings
from app.core.logging import logger
from app.models import DeployedService, ServiceStatus, utcnow
from app.services import alert_service, docker_service


def _restart_window_expired(service: DeployedService) -> bool:
    window = timedelta(minutes=settings.AUTO_RESTART_WINDOW_MINUTES)
    return service.last_restart_at is None or utcnow() - service.last_restart_at > window


async def heal_failed_services(db) -> int:
    """对 DB=RUNNING 但容器 exited 的服务执行限额内的自动重启，返回重启次数"""
    result = await db.execute(
        select(DeployedService).where(DeployedService.status == ServiceStatus.RUNNING)
    )
    healed = 0
    for svc in result.scalars().all():
        if not svc.container_id and not svc.container_name:
            continue

        status_info = await docker_service.get_container_status(svc)
        if status_info.get("error"):
            continue  # 节点不可达等探查异常交由心跳对账处理，避免误重启
        if not status_info.get("exists") or status_info.get("status") != "exited":
            continue

        if not _restart_window_expired(svc) and svc.restart_count >= settings.AUTO_RESTART_MAX:
            svc.status = ServiceStatus.ERROR
            svc.error_message = (
                f"容器反复退出，{settings.AUTO_RESTART_WINDOW_MINUTES} 分钟内已自动重启 "
                f"{svc.restart_count} 次，停止自动恢复，请人工排查"
            )
            await db.commit()
            await alert_service.notify(
                "service.restart_exhausted",
                f"服务 {svc.service_name}(id={svc.id}) 自动重启次数超限，容器持续退出",
                level="error",
            )
            continue

        try:
            await docker_service.start_service(svc)
        except Exception as e:
            # start_service 已把容器被删等服务标为 ERROR；失败留痕后交由下轮对账
            logger.warning(f"自愈重启失败 | service={svc.service_name} error={e}")
            await db.commit()
            continue

        svc.restart_count = svc.restart_count + 1 if not _restart_window_expired(svc) else 1
        svc.last_restart_at = utcnow()
        await db.commit()
        healed += 1
        logger.warning(
            f"自愈重启完成 | service={svc.service_name} restart_count={svc.restart_count}"
        )
    return healed
