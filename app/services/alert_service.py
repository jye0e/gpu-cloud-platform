"""
运营告警推送
- 配置 ALERT_WEBHOOK_URL 时向 webhook POST JSON（通用格式，适配飞书/企微自定义机器人需自行加网关转换）
- 未配置时仅写日志；推送失败只留痕，不影响业务流程
"""

from datetime import datetime, timezone

import httpx

from app.config import settings
from app.core.logging import logger


async def notify(event: str, message: str, level: str = "warning") -> None:
    logger.warning(f"告警 | event={event} level={level} message={message}")
    if not settings.ALERT_WEBHOOK_URL:
        return
    payload = {
        "event": event,
        "level": level,
        "message": message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": settings.node_name,
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(settings.ALERT_WEBHOOK_URL, json=payload)
        if resp.status_code >= 400:
            logger.error(f"告警 webhook 推送被拒绝: HTTP {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        logger.error(f"告警 webhook 推送失败: {e}")
