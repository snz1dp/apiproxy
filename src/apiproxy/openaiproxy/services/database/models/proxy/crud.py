# /*********************************************
#                    _ooOoo_
#                   o8888888o
#                   88" . "88
#                   (| -_- |)
#                   O\  =  /O
#                ____/`---'\____
#              .'  \\|     |//  `.
#             /  \\|||  :  |||//  \
#            /  _||||| -:- |||||-  \
#            |   | \\\  -  /// |   |
#            | \_|  ''\---/''  |   |
#            \  .-\__  `-`  ___/-. /
#          ___`. .'  /--.--\  `. . __
#       ."" '<  `.___\_<|>_/___.'  >'"".
#      | | :  `- \`.;`\ _ /`;.`/ - ` : | |
#      \  \ `-.   \_ __\ /__ _/   .-` /  /
# ======`-.____`-.___\_____/___.-`____.-'======
#                    `=---='

# ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
#            佛祖保佑       永无BUG
#            心外无法       法外无心
#            三宝弟子       三德子宏愿
# *********************************************/


from datetime import datetime, timedelta
from typing import Any, List, Optional, Tuple
from uuid import UUID, uuid4

from openaiproxy.logging import logger
from openaiproxy.services.database.models.node.model import Node, ProtocolType
from openaiproxy.services.database.models.proxy.model import (
    DatabaseTaskLock,
    ProxyInstance,
    ProxyNodeStatus,
    ProxyNodeStatusLog,
    RequestAction,
    VideoGenerationTask,
    VideoTaskStatus,
)
from openaiproxy.services.deps import async_session_scope
from openaiproxy.services.database.models.proxy.utils import (
    delete_proxy_node_status_by_ids,
)
from openaiproxy.services.database.utils import get_db_process_id
from openaiproxy.utils.sqlalchemy import parse_orderby_column
from openaiproxy.utils.timezone import current_timezone
from sqlmodel import delete, func, select, or_, text, update
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert


def _build_insert_statement(session: AsyncSession, model):
    """根据当前数据库方言构建插入语句。"""

    dialect_name = session.bind.dialect.name if session.bind is not None else ""
    if dialect_name == "sqlite":
        return sqlite_insert(model)
    return postgresql_insert(model)


def _is_sqlite_session(session: AsyncSession) -> bool:
    """判断当前会话是否使用 SQLite。"""

    return bool(session.bind is not None and session.bind.dialect.name == "sqlite")


def _coerce_video_task_status(status: VideoTaskStatus | str | None) -> VideoTaskStatus:
    """归一化视频任务状态值。"""

    if status is None:
        return VideoTaskStatus.dispatching
    if isinstance(status, VideoTaskStatus):
        return status
    return VideoTaskStatus(status)


async def acquire_database_task_lock(
    *,
    task_name: str,
    owner_token: str,
    lease_seconds: int,
    session: AsyncSession,
) -> bool:
    """尝试获取数据库级任务锁。"""

    now = datetime.now(tz=current_timezone())
    lease_until = now + timedelta(seconds=lease_seconds)
    update_stmt = (
        update(DatabaseTaskLock)
        .where(
            DatabaseTaskLock.task_name == task_name,
            or_(
                DatabaseTaskLock.lease_until <= now,
                DatabaseTaskLock.owner_token == owner_token,
            ),
        )
        .values(
            owner_token=owner_token,
            lease_until=lease_until,
            updated_at=now,
        )
    )
    update_result = await session.exec(update_stmt)
    if update_result.rowcount and update_result.rowcount > 0:
        await session.flush()
        return True

    insert_stmt = (
        _build_insert_statement(session, DatabaseTaskLock)
        .values(
            id=uuid4(),
            task_name=task_name,
            owner_token=owner_token,
            lease_until=lease_until,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["task_name"])
    )
    await session.exec(insert_stmt)
    await session.flush()
    lock_row = (
        await session.exec(
            select(DatabaseTaskLock).where(DatabaseTaskLock.task_name == task_name)
        )
    ).first()
    return bool(lock_row is not None and lock_row.owner_token == owner_token)


async def release_database_task_lock(
    *,
    task_name: str,
    owner_token: str,
    session: AsyncSession,
) -> bool:
    """释放当前持有的数据库级任务锁。"""

    now = datetime.now(tz=current_timezone())
    update_stmt = (
        update(DatabaseTaskLock)
        .where(
            DatabaseTaskLock.task_name == task_name,
            DatabaseTaskLock.owner_token == owner_token,
        )
        .values(lease_until=now, updated_at=now)
    )
    update_result = await session.exec(update_stmt)
    await session.flush()
    return bool(update_result.rowcount)


async def acquire_database_task_lock_transactionally(
    *,
    task_name: str,
    owner_token: str,
    lease_seconds: int,
) -> bool:
    """在数据库事务中尝试获取任务锁。"""

    async with async_session_scope() as session:
        return await acquire_database_task_lock(
            task_name=task_name,
            owner_token=owner_token,
            lease_seconds=lease_seconds,
            session=session,
        )


async def release_database_task_lock_transactionally(
    *,
    task_name: str,
    owner_token: str,
) -> None:
    """在数据库事务中释放任务锁。"""

    async with async_session_scope() as session:
        await release_database_task_lock(
            task_name=task_name,
            owner_token=owner_token,
            session=session,
        )


async def create_video_generation_task_entry(
    *,
    session: AsyncSession,
    task_payload: dict[str, Any],
) -> VideoGenerationTask:
    """创建一条视频生成任务记录。"""

    now = datetime.now(tz=current_timezone())
    normalized_payload = dict(task_payload)
    normalized_payload.setdefault('created_at', now)
    normalized_payload['updated_at'] = now
    normalized_payload['status'] = _coerce_video_task_status(
        normalized_payload.get('status')
    )
    task_entry = VideoGenerationTask(**normalized_payload)
    session.add(task_entry)
    await session.flush()
    await session.refresh(task_entry)
    return task_entry


async def select_video_generation_task_by_id(
    *,
    session: AsyncSession,
    task_id: UUID,
) -> Optional[VideoGenerationTask]:
    """按任务记录ID查询视频任务。"""

    return await session.get(VideoGenerationTask, task_id)


async def select_video_generation_task_by_video_id(
    *,
    session: AsyncSession,
    video_id: str,
) -> Optional[VideoGenerationTask]:
    """按下游视频任务ID查询视频任务。"""

    result = await session.exec(
        select(VideoGenerationTask).where(VideoGenerationTask.video_id == video_id)
    )
    return result.first()


async def update_video_generation_task_entry(
    *,
    session: AsyncSession,
    video_task: VideoGenerationTask,
    update_payload: dict[str, Any],
) -> VideoGenerationTask:
    """更新视频任务记录。"""

    now = datetime.now(tz=current_timezone())
    normalized_payload = dict(update_payload)
    normalized_payload['updated_at'] = now
    if 'status' in normalized_payload:
        normalized_payload['status'] = _coerce_video_task_status(
            normalized_payload.get('status')
        )

    for key, value in normalized_payload.items():
        setattr(video_task, key, value)

    session.add(video_task)
    await session.flush()
    await session.refresh(video_task)
    return video_task


async def select_recoverable_video_generation_tasks(
    *,
    session: AsyncSession,
    limit: int = 100,
) -> list[VideoGenerationTask]:
    """查询需要执行恢复轮询的视频任务。"""

    stmt = (
        select(VideoGenerationTask)
        .where(
            VideoGenerationTask.status.in_(
                [VideoTaskStatus.dispatching, VideoTaskStatus.processing]
            )
        )
        .order_by(VideoGenerationTask.updated_at.asc(), VideoGenerationTask.created_at.asc())
        .limit(limit)
    )
    result = await session.exec(stmt)
    return list(result.all())


async def delete_video_generation_tasks_before(
    *,
    session: AsyncSession,
    before: datetime,
    statuses: list[VideoTaskStatus] | None = None,
) -> int:
    """删除指定时间之前的终态视频任务记录。"""

    normalized_statuses = statuses or [
        VideoTaskStatus.succeeded,
        VideoTaskStatus.failed,
        VideoTaskStatus.canceled,
    ]
    stmt = (
        delete(VideoGenerationTask)
        .where(
            VideoGenerationTask.updated_at < before,
            VideoGenerationTask.status.in_(normalized_statuses),
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.exec(stmt)
    rowcount = result.rowcount
    if rowcount is None or rowcount < 0:
        return 0
    return int(rowcount)

async def select_proxy_instances(
    filter: str | None = None,
    orderby: str | None = None,
    offset: int = 0,
    limit: int = 100,
    instance_ids: List[UUID] | None = None,
    *,
    session: AsyncSession,
) -> List[ProxyInstance]:
    """查询代理实例"""
    smts = select(ProxyInstance)
    if filter:
        smts = smts.where(or_(
            ProxyInstance.instance_name.ilike(f"%{filter}%"),
            ProxyInstance.instance_ip.ilike(f"%{filter}%")
        ))

    if instance_ids:
        smts = smts.where(ProxyInstance.id.in_(instance_ids))

    smts = smts.order_by(parse_orderby_column(
        ProxyInstance, orderby, ProxyInstance.created_at.asc()
    ))
    smts = smts.offset(offset).limit(limit)
    result = await session.exec(smts)
    return result.all()

async def count_proxy_instances(
    filter: str | None = None,
    instance_ids: List[UUID] | None = None,
    *,
    session: AsyncSession,
) -> int:
    """统计代理实例数量"""
    smts = select(func.count(ProxyInstance.id))
    if filter:
        smts = smts.where(or_(
            ProxyInstance.instance_name.ilike(f"%{filter}%"),
            ProxyInstance.instance_ip.ilike(f"%{filter}%")
        ))

    if instance_ids:
        smts = smts.where(ProxyInstance.id.in_(instance_ids))

    result = await session.exec(smts)
    return result.one()

async def count_proxy_node_status(
    status_ids: List[UUID] | None = None,
    proxy_instance_ids: List[UUID] | None = None,
    node_ids: List[UUID] | None = None,
    avaiaible: bool | None = None,
    *,
    session: AsyncSession,
) -> int:
    """统计代理实例关联的节点数量"""
    smts = select(func.count(ProxyNodeStatus.id))
    if status_ids:
        smts = smts.where(ProxyNodeStatus.id.in_(status_ids))
    if proxy_instance_ids:
        smts = smts.where(ProxyNodeStatus.proxy_id.in_(proxy_instance_ids))
    if node_ids:
        smts = smts.where(ProxyNodeStatus.node_id.in_(node_ids))
    if avaiaible is not None:
        smts = smts.where(ProxyNodeStatus.available == avaiaible)
    result = await session.exec(smts)
    return result.one()

async def select_proxy_node_status(
    status_ids: List[UUID] | None = None,
    proxy_instance_ids: List[UUID] | None = None,
    node_ids: List[UUID] | None = None,
    avaiaible: bool | None = None,
    orderby: str | None = None,
    offset: int = 0,
    limit: int = 100,
    *,
    session: AsyncSession,
) -> List[ProxyNodeStatus]:
    """查询代理实例关联的节点状态"""
    smts = select(ProxyNodeStatus)
    if status_ids:
        smts = smts.where(ProxyNodeStatus.id.in_(status_ids))
    if proxy_instance_ids:
        smts = smts.where(ProxyNodeStatus.proxy_id.in_(proxy_instance_ids))
    if node_ids:
        smts = smts.where(ProxyNodeStatus.node_id.in_(node_ids))
    if avaiaible is not None:
        smts = smts.where(ProxyNodeStatus.available == avaiaible)

    smts = smts.order_by(parse_orderby_column(
        ProxyNodeStatus, orderby, ProxyNodeStatus.created_at.asc()
    ))
    smts = smts.offset(offset).limit(limit)
    result = await session.exec(smts)
    return result.all()


async def upsert_proxy_instance(
    *,
    session: AsyncSession,
    instance_name: str,
    instance_ip: str,
    instance_id: UUID,
    process_id: Optional[str] = None,
) -> ProxyInstance:
    """Create or update a proxy instance record."""

    proxy_row: Optional[ProxyInstance] = None

    if instance_id is not None:
        proxy_row = await session.get(ProxyInstance, instance_id)

    if proxy_row is None:
        stmt = select(ProxyInstance).where(
            ProxyInstance.instance_name == instance_name,
            ProxyInstance.instance_ip == instance_ip,
        )
        result = await session.exec(stmt)
        proxy_row = result.first()

    if proxy_row is None:
        insert_stmt = _build_insert_statement(session, ProxyInstance).values(
            id=instance_id or uuid4(),
            instance_name=instance_name,
            instance_ip=instance_ip,
            process_id=process_id,
        )
        if _is_sqlite_session(session):
            stmt = insert_stmt.on_conflict_do_nothing(index_elements=["id"])
        else:
            stmt = insert_stmt.on_conflict_do_nothing("openaiapi_proxy_pkey")
        await session.exec(stmt)
        await session.flush()

        stmt = select(ProxyInstance).where(
            ProxyInstance.instance_name == instance_name,
            ProxyInstance.instance_ip == instance_ip,
        )
        result = await session.exec(stmt)
        proxy_row = result.first()
    else:
        if instance_id is not None and proxy_row.id != instance_id:
            logger.warning(
                "代理实例已存在一个旧ID，保留使用旧ID={}",
                proxy_row.id,
            )
        proxy_row.instance_name = instance_name
        proxy_row.instance_ip = instance_ip
        proxy_row.process_id = process_id
        session.add(proxy_row)

    return proxy_row


async def upsert_proxy_instance_transactionally(
    *,
    instance_name: str,
    instance_ip: str,
    instance_id: UUID,
) -> tuple[Optional[ProxyInstance], str]:
    """在独立事务中注册或更新代理实例。"""

    async with async_session_scope() as session:
        db_process_id = await get_db_process_id(session)
        proxy_row = await upsert_proxy_instance(
            session=session,
            instance_id=instance_id,
            instance_name=instance_name,
            instance_ip=instance_ip,
            process_id=db_process_id,
        )
        return proxy_row, db_process_id


async def get_or_create_proxy_node_status(
    *,
    session: AsyncSession,
    node_id: UUID,
    proxy_id: Optional[UUID],
    status_id: Optional[UUID] = None,
) -> Optional[ProxyNodeStatus]:
    """Fetch an existing proxy node status or create one if absent."""

    node_row = await session.get(Node, node_id)
    if node_row is None:
        logger.warning('节点 {} 不存在，跳过代理节点状态写入', node_id)
        return None

    status_row: Optional[ProxyNodeStatus] = None

    if status_id is not None:
        status_row = await session.get(ProxyNodeStatus, status_id)

    if status_row is None:
        smts = select(ProxyNodeStatus).where(ProxyNodeStatus.node_id == node_id)
        if proxy_id is None:
            smts = smts.where(ProxyNodeStatus.proxy_id.is_(None))
        else:
            smts = smts.where(ProxyNodeStatus.proxy_id == proxy_id)
        result = await session.exec(smts)
        status_row = result.first()

    if status_row is None:
        insert_stmt = _build_insert_statement(session, ProxyNodeStatus).values(
            node_id=node_id, proxy_id=proxy_id
        )
        if _is_sqlite_session(session):
            smts = insert_stmt.on_conflict_do_nothing(index_elements=["node_id", "proxy_id"])
        else:
            smts = insert_stmt.on_conflict_do_nothing("uix_openaiapi_status_node_proxy")
        await session.exec(smts)
        await session.flush()

        smts = select(ProxyNodeStatus).where(ProxyNodeStatus.node_id == node_id)
        if proxy_id is None:
            smts = smts.where(ProxyNodeStatus.proxy_id.is_(None))
        else:
            smts = smts.where(ProxyNodeStatus.proxy_id == proxy_id)
        result = await session.exec(smts)
        status_row = result.first()
    return status_row


async def upsert_proxy_node_status(
    *,
    session: AsyncSession,
    node_id: UUID,
    proxy_id: Optional[UUID],
    status_id: Optional[UUID],
    unfinished: int,
    latency: float,
    speed: float,
    avaiaible: bool,
) -> Optional[ProxyNodeStatus]:
    """Ensure and update a proxy node status record.

    For proxy-bound rows, prefer a single SQL upsert keyed by ``node_id`` and
    ``proxy_id``. This avoids holding a stale ORM entity across concurrent
    refresh flows, which can otherwise surface as ``StaleDataError`` when a
    previously loaded row is replaced or removed before flush.

    Args:
        session (AsyncSession): The active database session.
        node_id (UUID): The node identifier.
        proxy_id (Optional[UUID]): The proxy instance identifier.
        status_id (Optional[UUID]): Cached status identifier used as a fast path
            for non proxy-bound lookups.
        unfinished (int): The unfinished request count.
        latency (float): The observed average latency.
        speed (float): The derived processing speed.
        avaiaible (bool): The current availability flag.

    Returns:
        Optional[ProxyNodeStatus]: The persisted status row, or ``None`` when
            the node no longer exists.
    """

    node_row = await session.get(Node, node_id)
    if node_row is None:
        logger.warning('节点 {} 不存在，跳过代理节点状态更新', node_id)
        return None

    if proxy_id is None:
        status_row = await get_or_create_proxy_node_status(
            session=session,
            node_id=node_id,
            proxy_id=proxy_id,
            status_id=status_id,
        )
        status_row.unfinished = unfinished
        status_row.latency = latency
        status_row.speed = speed
        status_row.avaiaible = avaiaible
        session.add(status_row)
        await session.flush()
        return status_row

    updated_at = datetime.now(tz=current_timezone())
    insert_stmt = (
        _build_insert_statement(session, ProxyNodeStatus)
        .values(
            id=status_id or uuid4(),
            node_id=node_id,
            proxy_id=proxy_id,
            unfinished=unfinished,
            latency=latency,
            speed=speed,
            avaiaible=avaiaible,
            updated_at=updated_at,
        )
    )
    if _is_sqlite_session(session):
        stmt = insert_stmt.on_conflict_do_update(
            index_elements=["node_id", "proxy_id"],
            set_={
                "unfinished": unfinished,
                "latency": latency,
                "speed": speed,
                "avaiaible": avaiaible,
                "updated_at": updated_at,
            },
        )
    else:
        stmt = insert_stmt.on_conflict_do_update(
            constraint="uix_openaiapi_status_node_proxy",
            set_={
                "unfinished": unfinished,
                "latency": latency,
                "speed": speed,
                "avaiaible": avaiaible,
                "updated_at": updated_at,
            },
        )
    stmt = stmt.returning(ProxyNodeStatus.id)
    result = await session.exec(stmt)
    resolved_status_id = result.one()
    await session.flush()

    status_row = await session.get(
        ProxyNodeStatus,
        resolved_status_id,
        populate_existing=True,
    )
    if status_row is not None:
        return status_row

    status_row = await get_or_create_proxy_node_status(
        session=session,
        node_id=node_id,
        proxy_id=proxy_id,
        status_id=resolved_status_id,
    )
    return status_row


async def create_proxy_node_status_log_entry(
    *,
    session: AsyncSession,
    node_id: UUID,
    proxy_id: UUID,
    status_id: UUID,
    ownerapp_id: Optional[str],
    request_protocol: ProtocolType,
    model_name: Optional[str],
    action: RequestAction,
    start_at: datetime,
    end_at: Optional[datetime],
    latency: float,
    request_tokens: int,
    response_tokens: int,
    total_tokens: int = 0,
    cached_tokens: Optional[int] = None,
    stream: bool = False,
    error: bool = False,
    first_response_at: Optional[datetime] = None,
    error_message: Optional[str] = None,
    error_stack: Optional[str] = None,
    request_data: Optional[str] = None,
    response_data: Optional[str] = None,
    abort: bool = False,
    client_ip: Optional[str] = None,
    node_api_key_id: Optional[UUID] = None,
    user_id: Optional[str] = None,
    username: Optional[str] = None,
    flow_id: Optional[str] = None,
    session_id: Optional[str] = None,
    run_id: Optional[str] = None,
    request_id: Optional[str] = None,
    prefix_fingerprint: Optional[str] = None,
    affinity_key_hash: Optional[str] = None,
    affinity_result: Optional[str] = None,
) -> ProxyNodeStatusLog:
    """Create a proxy node status log entry."""

    log_entry = ProxyNodeStatusLog(
        node_id=node_id,
        proxy_id=proxy_id,
        status_id=status_id,
        ownerapp_id=ownerapp_id,
        request_protocol=request_protocol,
        action=action,
        model_name=model_name,
        start_at=start_at,
        end_at=end_at,
        latency=latency,
        request_tokens=request_tokens,
        response_tokens=response_tokens,
        total_tokens=total_tokens,
        cached_tokens=cached_tokens,
        stream=stream,
        error=error,
        first_response_at=first_response_at,
        error_message=error_message,
        error_stack=error_stack,
        request_data=request_data,
        response_data=response_data,
        abort=abort,
        client_ip=client_ip,
        node_api_key_id=node_api_key_id,
        user_id=user_id,
        username=username,
        flow_id=flow_id,
        session_id=session_id,
        run_id=run_id,
        request_id=request_id,
        prefix_fingerprint=prefix_fingerprint,
        affinity_key_hash=affinity_key_hash,
        affinity_result=affinity_result,
        process_id=await get_db_process_id(session)
    )
    session.add(log_entry)
    await session.flush()

    return log_entry


async def update_proxy_node_status_log_entry(
    *,
    session: AsyncSession,
    log_id: UUID,
    end_at: Optional[datetime] = None,
    first_response_at: Optional[datetime] = None,
    latency: Optional[float] = None,
    request_tokens: Optional[int] = None,
    response_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
    cached_tokens: Optional[int] = None,
    request_protocol: Optional[ProtocolType] = None,
    error: Optional[bool] = None,
    error_message: Optional[str] = None,
    error_stack: Optional[str] = None,
    request_data: Optional[str] = None,
    response_data: Optional[str] = None,
    abort: Optional[bool] = None,
    node_api_key_id: Optional[UUID] = None,
) -> Optional[ProxyNodeStatusLog]:
    """Update a proxy node status log entry."""

    log_entry = await session.get(ProxyNodeStatusLog, log_id)
    if log_entry is None:
        return None

    if end_at is not None:
        log_entry.end_at = end_at
        log_entry.process_id = None

    if first_response_at is not None:
        log_entry.first_response_at = first_response_at

    if latency is not None:
        log_entry.latency = latency
    if request_tokens is not None:
        log_entry.request_tokens = request_tokens
    if response_tokens is not None:
        log_entry.response_tokens = response_tokens
    if total_tokens is not None:
        log_entry.total_tokens = total_tokens
    if cached_tokens is not None:
        log_entry.cached_tokens = cached_tokens
    if request_protocol is not None:
        log_entry.request_protocol = request_protocol
    if error is not None:
        log_entry.error = error
    if error_message is not None:
        log_entry.error_message = error_message
    if error_stack is not None:
        log_entry.error_stack = error_stack
    if request_data is not None:
        log_entry.request_data = request_data
    if response_data is not None:
        log_entry.response_data = response_data
    if abort is not None:
        log_entry.abort = abort
    if node_api_key_id is not None:
        log_entry.node_api_key_id = node_api_key_id

    session.add(log_entry)
    await session.flush()
    return log_entry


async def fetch_proxy_node_metrics(
    *,
    session: AsyncSession,
    node_id: UUID,
    proxy_id: Optional[UUID],
    history_limit: int,
) -> Tuple[int, Optional[float], Optional[float], List[float]]:
    """Aggregate runtime metrics for a node from status logs."""

    if history_limit <= 0:
        history_limit = 1

    base_filters = [ProxyNodeStatusLog.node_id == node_id]
    if proxy_id is None:
        base_filters.append(ProxyNodeStatusLog.proxy_id.is_(None))
    else:
        base_filters.append(ProxyNodeStatusLog.proxy_id == proxy_id)

    unfinished_stmt = (
        select(func.count(ProxyNodeStatusLog.id))
        .where(*base_filters)
        .where(ProxyNodeStatusLog.end_at.is_(None))
    )

    unfinished_result = await session.exec(unfinished_stmt)
    unfinished_count = unfinished_result.one()

    latency_stmt = (
        select(ProxyNodeStatusLog.latency)
        .where(*base_filters)
        .where(ProxyNodeStatusLog.end_at.is_not(None))
        .where(ProxyNodeStatusLog.latency.is_not(None))
        .order_by(ProxyNodeStatusLog.end_at.desc())
        .limit(history_limit)
    )
    latency_result = await session.exec(latency_stmt)
    latency_desc = [float(item) for item in latency_result.all() if item is not None and item >= 0]
    latency_samples = list(reversed(latency_desc))

    average_latency = None
    if latency_desc:
        average_latency = float(sum(latency_desc) / len(latency_desc))

    speed = None
    if average_latency and average_latency > 0:
        speed = 1.0 / average_latency

    return unfinished_count, average_latency, speed, latency_samples


async def delete_stale_proxy_node_status(
    *,
    session: AsyncSession,
    before: datetime,
    exclude_proxy_id: Optional[UUID] = None,
) -> int:
    """Delete proxy node status rows updated before a given time."""

    smts = select(ProxyNodeStatus).where(ProxyNodeStatus.updated_at < before)
    if exclude_proxy_id is None:
        smts = smts.where(ProxyNodeStatus.proxy_id.is_not(None))
    else:
        smts = smts.where(or_(
            ProxyNodeStatus.proxy_id.is_(None),
            ProxyNodeStatus.proxy_id != exclude_proxy_id,
        ))

    result = await session.exec(smts)
    rows = result.all()
    if not rows:
        return 0

    return await delete_proxy_node_status_by_ids(
        session=session,
        status_ids=[row.id for row in rows],
    )

async def failed_notin_proccessing_node_status_logs(
    *,
    session: AsyncSession
) -> None:
    """将当前未完成且在处理但数据库连接进程已不存在的非结构化数据块记录标记为失败"""
    active_pids_subquery = text("(SELECT pid::text FROM pg_stat_activity)")
    stmt = (
        update(ProxyNodeStatusLog)
        .where(
            ProxyNodeStatusLog.end_at.is_(None),
            ProxyNodeStatusLog.process_id.not_in(active_pids_subquery)
        )
        .values(
            error=True,
            error_message="代理进程异常终止"
        )
    )
    result = await session.exec(stmt)
    rowcount = result.rowcount
    if rowcount is None or rowcount < 0:
        return 0
    return int(rowcount)


async def failed_notin_proccessing_node_status_logs_transactionally() -> int:
    """在独立事务中标记异常终止代理遗留的日志记录。"""

    async with async_session_scope() as session:
        return await failed_notin_proccessing_node_status_logs(session=session)

async def delete_proxy_node_status_logs_before(
    *,
    session: AsyncSession,
    before: datetime,
) -> int:
    """删除在指定时间之前开始的节点日志条目。"""

    stmt = delete(ProxyNodeStatusLog).where(
        ProxyNodeStatusLog.end_at.is_not(None),
        ProxyNodeStatusLog.end_at < before,
    )

    result = await session.exec(stmt)
    rowcount = result.rowcount
    if rowcount is None or rowcount < 0:
        return 0
    return int(rowcount)


async def delete_proxy_node_status_logs_before_transactionally(*, before: datetime) -> int:
    """在独立事务中删除指定时间前结束的节点日志。"""

    async with async_session_scope() as session:
        return await delete_proxy_node_status_logs_before(
            session=session,
            before=before,
        )


async def select_proxy_node_status_logs(
    log_ids: List[UUID] | None = None,
    node_ids: List[UUID] | None = None,
    proxy_ids: List[UUID] | None = None,
    status_ids: List[UUID] | None = None,
    node_api_key_ids: List[UUID] | None = None,
    actions: List[RequestAction | str] | None = None,
    ownerapp_id: Optional[str] = None,
    model_name: Optional[str] = None,
    user_id: Optional[str] = None,
    username: Optional[str] = None,
    flow_id: Optional[str] = None,
    session_id: Optional[str] = None,
    run_id: Optional[str] = None,
    request_id: Optional[str] = None,
    prefix_fingerprint: Optional[str] = None,
    affinity_key_hash: Optional[str] = None,
    affinity_result: Optional[str] = None,
    error: Optional[bool] = None,
    abort: Optional[bool] = None,
    stream: Optional[bool] = None,
    processing: Optional[bool] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    orderby: str | None = None,
    offset: int = 0,
    limit: int = 100,
    *,
    session: AsyncSession,
) -> List[ProxyNodeStatusLog]:
    """查询节点请求日志。

    支持按太乙智启用户身份字段（user_id/username/flow_id/session_id/run_id/request_id）
    过滤，语义与 ownerapp_id 一致：非空字符串精确匹配，空字符串匹配 NULL。
    """
    smts = select(ProxyNodeStatusLog)

    if log_ids:
        smts = smts.where(ProxyNodeStatusLog.id.in_(log_ids))
    if node_ids:
        smts = smts.where(ProxyNodeStatusLog.node_id.in_(node_ids))
    if proxy_ids:
        smts = smts.where(ProxyNodeStatusLog.proxy_id.in_(proxy_ids))
    if status_ids:
        smts = smts.where(ProxyNodeStatusLog.status_id.in_(status_ids))
    if node_api_key_ids:
        smts = smts.where(ProxyNodeStatusLog.node_api_key_id.in_(node_api_key_ids))

    if ownerapp_id is not None:
        if ownerapp_id:
            smts = smts.where(ProxyNodeStatusLog.ownerapp_id == ownerapp_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.ownerapp_id.is_(None))

    if model_name is not None:
        if model_name:
            smts = smts.where(ProxyNodeStatusLog.model_name == model_name)
        else:
            smts = smts.where(ProxyNodeStatusLog.model_name.is_(None))

    if user_id is not None:
        if user_id:
            smts = smts.where(ProxyNodeStatusLog.user_id == user_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.user_id.is_(None))
    if username is not None:
        if username:
            smts = smts.where(ProxyNodeStatusLog.username == username)
        else:
            smts = smts.where(ProxyNodeStatusLog.username.is_(None))
    if flow_id is not None:
        if flow_id:
            smts = smts.where(ProxyNodeStatusLog.flow_id == flow_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.flow_id.is_(None))
    if session_id is not None:
        if session_id:
            smts = smts.where(ProxyNodeStatusLog.session_id == session_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.session_id.is_(None))
    if run_id is not None:
        if run_id:
            smts = smts.where(ProxyNodeStatusLog.run_id == run_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.run_id.is_(None))
    if request_id is not None:
        if request_id:
            smts = smts.where(ProxyNodeStatusLog.request_id == request_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.request_id.is_(None))
    if prefix_fingerprint is not None:
        if prefix_fingerprint:
            smts = smts.where(ProxyNodeStatusLog.prefix_fingerprint == prefix_fingerprint)
        else:
            smts = smts.where(ProxyNodeStatusLog.prefix_fingerprint.is_(None))
    if affinity_key_hash is not None:
        if affinity_key_hash:
            smts = smts.where(ProxyNodeStatusLog.affinity_key_hash == affinity_key_hash)
        else:
            smts = smts.where(ProxyNodeStatusLog.affinity_key_hash.is_(None))
    if affinity_result is not None:
        if affinity_result:
            smts = smts.where(ProxyNodeStatusLog.affinity_result == affinity_result)
        else:
            smts = smts.where(ProxyNodeStatusLog.affinity_result.is_(None))

    if error is not None:
        smts = smts.where(ProxyNodeStatusLog.error == error)
    if abort is not None:
        smts = smts.where(ProxyNodeStatusLog.abort == abort)
    if stream is not None:
        smts = smts.where(ProxyNodeStatusLog.stream == stream)
    if processing is not None:
        smts = smts.where(
            ProxyNodeStatusLog.end_at.is_(None)
            if processing else ProxyNodeStatusLog.end_at.is_not(None)
        )

    if actions is not None and len(actions) > 0:
        action_values = [
            action.value if isinstance(action, RequestAction) else str(action)
            for action in actions
        ]
        smts = smts.where(ProxyNodeStatusLog.action.in_(action_values))

    if start_time is not None:
        smts = smts.where(ProxyNodeStatusLog.start_at >= start_time)

    if end_time is not None:
        smts = smts.where(ProxyNodeStatusLog.start_at <= end_time)

    smts = smts.order_by(parse_orderby_column(
        ProxyNodeStatusLog, orderby, ProxyNodeStatusLog.start_at.desc()
    ))
    smts = smts.offset(offset).limit(limit)

    result = await session.exec(smts)
    return result.all()


async def count_proxy_node_status_logs(
    log_ids: List[UUID] | None = None,
    node_ids: List[UUID] | None = None,
    proxy_ids: List[UUID] | None = None,
    status_ids: List[UUID] | None = None,
    node_api_key_ids: List[UUID] | None = None,
    actions: List[RequestAction | str] | None = None,
    ownerapp_id: Optional[str] = None,
    model_name: Optional[str] = None,
    user_id: Optional[str] = None,
    username: Optional[str] = None,
    flow_id: Optional[str] = None,
    session_id: Optional[str] = None,
    run_id: Optional[str] = None,
    request_id: Optional[str] = None,
    prefix_fingerprint: Optional[str] = None,
    affinity_key_hash: Optional[str] = None,
    affinity_result: Optional[str] = None,
    error: Optional[bool] = None,
    abort: Optional[bool] = None,
    stream: Optional[bool] = None,
    processing: Optional[bool] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    *,
    session: AsyncSession,
) -> int:
    """统计节点请求日志数量。

    支持按太乙智启用户身份字段（user_id/username/flow_id/session_id/run_id/request_id）
    过滤，语义与 select_proxy_node_status_logs 一致。
    """
    smts = select(func.count(ProxyNodeStatusLog.id))

    if log_ids:
        smts = smts.where(ProxyNodeStatusLog.id.in_(log_ids))
    if node_ids:
        smts = smts.where(ProxyNodeStatusLog.node_id.in_(node_ids))
    if proxy_ids:
        smts = smts.where(ProxyNodeStatusLog.proxy_id.in_(proxy_ids))
    if status_ids:
        smts = smts.where(ProxyNodeStatusLog.status_id.in_(status_ids))
    if node_api_key_ids:
        smts = smts.where(ProxyNodeStatusLog.node_api_key_id.in_(node_api_key_ids))

    if ownerapp_id is not None:
        if ownerapp_id:
            smts = smts.where(ProxyNodeStatusLog.ownerapp_id == ownerapp_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.ownerapp_id.is_(None))

    if actions is not None and len(actions) > 0:
        action_values = [
            action.value if isinstance(action, RequestAction) else str(action)
            for action in actions
        ]
        smts = smts.where(ProxyNodeStatusLog.action.in_(action_values))

    if model_name is not None:
        if model_name:
            smts = smts.where(ProxyNodeStatusLog.model_name == model_name)
        else:
            smts = smts.where(ProxyNodeStatusLog.model_name.is_(None))

    if user_id is not None:
        if user_id:
            smts = smts.where(ProxyNodeStatusLog.user_id == user_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.user_id.is_(None))
    if username is not None:
        if username:
            smts = smts.where(ProxyNodeStatusLog.username == username)
        else:
            smts = smts.where(ProxyNodeStatusLog.username.is_(None))
    if flow_id is not None:
        if flow_id:
            smts = smts.where(ProxyNodeStatusLog.flow_id == flow_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.flow_id.is_(None))
    if session_id is not None:
        if session_id:
            smts = smts.where(ProxyNodeStatusLog.session_id == session_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.session_id.is_(None))
    if run_id is not None:
        if run_id:
            smts = smts.where(ProxyNodeStatusLog.run_id == run_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.run_id.is_(None))
    if request_id is not None:
        if request_id:
            smts = smts.where(ProxyNodeStatusLog.request_id == request_id)
        else:
            smts = smts.where(ProxyNodeStatusLog.request_id.is_(None))
    if prefix_fingerprint is not None:
        if prefix_fingerprint:
            smts = smts.where(ProxyNodeStatusLog.prefix_fingerprint == prefix_fingerprint)
        else:
            smts = smts.where(ProxyNodeStatusLog.prefix_fingerprint.is_(None))
    if affinity_key_hash is not None:
        if affinity_key_hash:
            smts = smts.where(ProxyNodeStatusLog.affinity_key_hash == affinity_key_hash)
        else:
            smts = smts.where(ProxyNodeStatusLog.affinity_key_hash.is_(None))
    if affinity_result is not None:
        if affinity_result:
            smts = smts.where(ProxyNodeStatusLog.affinity_result == affinity_result)
        else:
            smts = smts.where(ProxyNodeStatusLog.affinity_result.is_(None))

    if start_time is not None:
        smts = smts.where(ProxyNodeStatusLog.start_at >= start_time)

    if end_time is not None:
        smts = smts.where(ProxyNodeStatusLog.start_at <= end_time)

    if error is not None:
        smts = smts.where(ProxyNodeStatusLog.error == error)
    if abort is not None:
        smts = smts.where(ProxyNodeStatusLog.abort == abort)
    if stream is not None:
        smts = smts.where(ProxyNodeStatusLog.stream == stream)
    if processing is not None:
        smts = smts.where(
            ProxyNodeStatusLog.end_at.is_(None)
            if processing else ProxyNodeStatusLog.end_at.is_not(None)
        )

    result = await session.exec(smts)
    return result.one()


async def select_cache_hit_stats(
    *,
    session: AsyncSession,
    group_by: str = 'app',
    ownerapp_ids: Optional[List[str]] = None,
    node_ids: List[UUID] | None = None,
    model_name: Optional[str] = None,
    affinity_key_hash: Optional[str] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    limit: int = 100,
) -> List[dict]:
    """按应用/节点/亲和键/路由结果聚合缓存命中率。

    口径：命中率仅统计后端上报了缓存命中数的业务请求（cached_tokens 非 NULL，含上报 0），
    排除健康探测（含失败请求），hit_rate = sum(cached_tokens) / sum(request_tokens)。
    unreported_count 为同分组内未上报缓存命中数的业务请求数，用于计算缓存上报率。
    """
    group_columns = {
        'app': ProxyNodeStatusLog.ownerapp_id,
        'node': ProxyNodeStatusLog.node_id,
        'affinity_key': ProxyNodeStatusLog.affinity_key_hash,
        'affinity_result': ProxyNodeStatusLog.affinity_result,
    }
    if group_by not in group_columns:
        raise ValueError(f'不支持的聚合维度: {group_by}')
    group_column = group_columns[group_by]

    reported = ProxyNodeStatusLog.cached_tokens.is_not(None)
    total_request_tokens = func.coalesce(
        func.sum(ProxyNodeStatusLog.request_tokens).filter(reported), 0)
    stmt = (
        select(
            group_column.label('group_key'),
            func.count(ProxyNodeStatusLog.id).filter(reported).label('request_count'),
            func.coalesce(func.sum(ProxyNodeStatusLog.cached_tokens).filter(reported),
                          0).label('cached_tokens'),
            total_request_tokens.label('request_tokens'),
            func.count(ProxyNodeStatusLog.id).filter(~reported).label('unreported_count'),
        )
        .where(ProxyNodeStatusLog.action != RequestAction.healthcheck)
        .group_by(group_column)
        .order_by(total_request_tokens.desc())
        .limit(limit)
    )

    if ownerapp_ids is not None:
        stmt = stmt.where(ProxyNodeStatusLog.ownerapp_id.in_(ownerapp_ids))
    if node_ids:
        stmt = stmt.where(ProxyNodeStatusLog.node_id.in_(node_ids))
    if model_name is not None:
        if model_name:
            stmt = stmt.where(ProxyNodeStatusLog.model_name == model_name)
        else:
            stmt = stmt.where(ProxyNodeStatusLog.model_name.is_(None))
    if affinity_key_hash is not None:
        if affinity_key_hash:
            stmt = stmt.where(
                ProxyNodeStatusLog.affinity_key_hash == affinity_key_hash)
        else:
            stmt = stmt.where(ProxyNodeStatusLog.affinity_key_hash.is_(None))
    if start_time is not None:
        stmt = stmt.where(ProxyNodeStatusLog.start_at >= start_time)
    if end_time is not None:
        stmt = stmt.where(ProxyNodeStatusLog.start_at <= end_time)

    result = await session.exec(stmt)
    stats: List[dict] = []
    for group_key, request_count, cached_tokens, request_tokens, unreported_count in result.all():
        cached_tokens = int(cached_tokens or 0)
        request_tokens = int(request_tokens or 0)
        stats.append({
            'group_key': str(group_key) if group_key is not None else None,
            'request_count': int(request_count),
            'cached_tokens': cached_tokens,
            'request_tokens': request_tokens,
            'unreported_count': int(unreported_count or 0),
            'hit_rate': cached_tokens / request_tokens if request_tokens > 0 else 0.0,
        })
    return stats


async def select_node_names(
    *,
    session: AsyncSession,
    node_ids: List[UUID],
) -> dict[UUID, str]:
    """按节点ID批量查询节点显示名称，名称为空时回退为节点地址。

    用于缓存命中统计在分组后补充节点名称，避免日志大表关联节点表。
    """
    if not node_ids:
        return {}
    stmt = select(Node.id, Node.name, Node.url).where(Node.id.in_(node_ids))
    result = await session.exec(stmt)
    return {node_id: name or url for node_id, name, url in result.all()}


async def delete_proxy_node_status_logs_by_node_ids(
    *,
    session: AsyncSession,
    node_ids: List[UUID],
) -> int:
    """按节点 ID 批量删除节点日志。"""
    if not node_ids:
        return 0

    stmt = (
        delete(ProxyNodeStatusLog)
        .where(ProxyNodeStatusLog.node_id.in_(node_ids))
        .execution_options(synchronize_session=False)
    )
    result = await session.exec(stmt)
    rowcount = result.rowcount
    if rowcount is None or rowcount < 0:
        return 0
    return int(rowcount)


async def delete_proxy_node_status_by_node_ids(
    *,
    session: AsyncSession,
    node_ids: List[UUID],
) -> int:
    """按节点 ID 批量删除节点状态。"""
    if not node_ids:
        return 0

    stmt = (
        delete(ProxyNodeStatus)
        .where(ProxyNodeStatus.node_id.in_(node_ids))
        .execution_options(synchronize_session=False)
    )
    result = await session.exec(stmt)
    rowcount = result.rowcount
    if rowcount is None or rowcount < 0:
        return 0
    return int(rowcount)


async def restore_proxy_node_status_availability_by_node_url(
    *,
    session: AsyncSession,
    node_url: str,
) -> int:
    """将指定节点的所有代理实例状态恢复为可用。

    当节点因配置变更（如 API Key 更新）需要恢复时，
    将该节点在所有代理实例中的 avaiaible 标记设为 True，
    确保多实例部署时所有实例都能在下一轮配置刷新中恢复该节点。

    Args:
        session: 数据库会话。
        node_url: 节点 URL。

    Returns:
        int: 受影响的行数。
    """
    node_row = (await session.exec(
        select(Node).where(Node.url == node_url)
    )).first()
    if node_row is None:
        return 0

    stmt = (
        update(ProxyNodeStatus)
        .where(ProxyNodeStatus.node_id == node_row.id)
        .values(
            avaiaible=True,
            updated_at=datetime.now(tz=current_timezone()),
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.exec(stmt)
    await session.commit()
    rowcount = result.rowcount
    if rowcount is None or rowcount < 0:
        return 0
    return int(rowcount)
