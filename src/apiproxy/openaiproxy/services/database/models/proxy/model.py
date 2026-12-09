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

import os
from datetime import datetime
from typing import Any, Optional
from uuid import UUID, uuid4
from openaiproxy.utils.timezone import current_timezone
from sqlalchemy import (
    JSON, VARCHAR, Boolean, Column, DateTime, LargeBinary, Text, func,
    Enum as SAEnum, ForeignKeyConstraint, UniqueConstraint, text
)
from sqlmodel import Field, SQLModel
from enum import Enum
from openaiproxy.services.database.models.node.model import ProtocolType

class ProxyInstance(SQLModel, table=True):
    """代理实例"""

    __tablename__ = "openaiapi_proxy"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """代理实例ID"""

    instance_name: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """代理实例名称"""

    instance_ip: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """实例IP地址"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """更新时间"""

    process_id: Optional[str] = Field(
        default_factory=lambda: str(os.getpid()),
        max_length=30,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """处理进程ID"""


class DatabaseTaskLock(SQLModel, table=True):
    """数据库级任务锁记录。"""

    __tablename__ = "openaiapi_task_locks"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """任务锁记录ID"""

    task_name: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """任务名称唯一键"""

    owner_token: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """当前锁持有者标识"""

    lease_until: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """锁租约到期时间"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """更新时间"""

    __table_args__ = (
        UniqueConstraint("task_name", name="uix_openaiapi_task_locks_task_name"),
    )

class ProxyNodeStatus(SQLModel, table=True):
    """Node status model for database table."""

    __tablename__ = "openaiapi_status"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """状态ID"""

    node_id: UUID = Field(nullable=False, index=True)
    """节点ID"""

    proxy_id: Optional[UUID] = Field(nullable=True, index=True)
    """代理实例ID"""

    unfinished: int = Field(default=0, nullable=False)
    """未完成请求数"""

    latency: float = Field(default=0.0, nullable=False)
    """最后耗时，单位秒"""

    speed: float = Field(default=-1, nullable=False)
    """处理速度，单位请求数/秒"""

    avaiaible: bool = Field(default=True, nullable=False, index=True)
    """节点可用状态"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """更新时间"""

    __table_args__ = (
        UniqueConstraint("node_id", "proxy_id", name="uix_openaiapi_status_node_proxy"),
        ForeignKeyConstraint(["node_id"], ["openaiapi_nodes.id"], name="openaiapi_status_node_fkey"),
        ForeignKeyConstraint(["proxy_id"], ["openaiapi_proxy.id"], name="openaiapi_status_proxy_fkey"),
    )

class RequestAction(Enum):
    """日志类型枚举"""

    completions = "completions"

    responses = "responses"

    audio_speech = "audio_speech"

    audio_transcriptions = "audio_transcriptions"

    audio_translations = "audio_translations"

    embeddings = "embeddings"

    images_edits = "images_edits"

    images_generations = "images_generations"

    images_variations = "images_variations"

    videos_cancel = "videos_cancel"

    videos_content = "videos_content"

    videos_generations = "videos_generations"

    videos_retrieve = "videos_retrieve"

    healthcheck = "healthcheck"

    rerankdocs = "rerankdocs"

    decisions = "decisions"


class VideoTaskStatus(Enum):
    """视频任务状态枚举。"""

    dispatching = "dispatching"

    processing = "processing"

    succeeded = "succeeded"

    failed = "failed"

    canceled = "canceled"


class VideoGenerationTask(SQLModel, table=True):
    """持久化的视频生成任务记录。"""

    __tablename__ = "openaiapi_video_tasks"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """任务记录ID"""

    video_id: Optional[str] = Field(
        default=None,
        sa_column=Column(VARCHAR(191), index=True, nullable=True),
    )
    """下游视频任务ID"""

    request_log_id: Optional[UUID] = Field(default=None, index=True)
    """关联的视频生成请求日志ID"""

    node_id: Optional[UUID] = Field(default=None, index=True)
    """关联的节点ID"""

    ownerapp_id: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, index=True, nullable=True),
    )
    """所属应用ID"""

    api_key_id: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, index=True, nullable=True),
    )
    """所属北向API Key ID"""

    model_name: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, index=True, nullable=True),
    )
    """任务对应模型名"""

    status: VideoTaskStatus = Field(
        default=VideoTaskStatus.dispatching,
        sa_column=Column(
            SAEnum(
                VideoTaskStatus,
                name='videotaskstatus',
                values_callable=lambda enum_cls: [member.value for member in enum_cls],
            ),
            nullable=False,
            index=True,
        ),
    )
    """当前任务状态"""

    node_url: str = Field(sa_column=Column(Text, nullable=False))
    """任务实际转发到的节点URL"""

    backend_api_key: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )
    """下游节点API Key快照"""

    protocol_type: ProtocolType = Field(
        default=ProtocolType.openai,
        sa_column=Column(
            SAEnum(ProtocolType, name='protocol_type_enum'),
            nullable=False,
            index=True,
        ),
    )
    """任务对应下游协议类型"""

    request_proxy_url: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )
    """下游请求代理地址快照"""

    request_payload: Optional[dict[str, Any]] = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    """创建任务时的请求体"""

    create_response_payload: Optional[dict[str, Any]] = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    """创建任务时的结构化响应体"""

    latest_response_payload: Optional[dict[str, Any]] = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    """最近一次结构化查询响应体"""

    latest_response_text: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )
    """最近一次原始文本响应体"""

    error_message: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )
    """最近一次错误信息"""

    recovery_attempts: int = Field(default=0, nullable=False)
    """恢复轮询尝试次数"""

    content_type: Optional[str] = Field(
        default=None,
        sa_column=Column(VARCHAR(255), nullable=True),
    )
    """缓存的视频内容类型"""

    content_filename: Optional[str] = Field(
        default=None,
        sa_column=Column(VARCHAR(255), nullable=True),
    )
    """缓存的视频文件名"""

    content_size: Optional[int] = Field(default=None, nullable=True)
    """缓存的视频内容字节数"""

    content_data: Optional[bytes] = Field(
        default=None,
        sa_column=Column(LargeBinary, nullable=True),
    )
    """缓存的视频内容二进制"""

    last_recovered_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
        default=None,
    )
    """最近一次恢复轮询时间"""

    completed_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
        default=None,
    )
    """任务进入终态的时间"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """更新时间"""

    __table_args__ = (
        UniqueConstraint("video_id", name="uix_openaiapi_video_tasks_video_id"),
        ForeignKeyConstraint(["node_id"], ["openaiapi_nodes.id"], name="openaiapi_video_tasks_node_fkey"),
    )

class ProxyNodeStatusLog(SQLModel, table=True):
    """节点请求纪录."""

    __tablename__ = "openaiapi_nodelogs"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """日志ID"""

    node_id: UUID = Field(nullable=False, index=True)
    """节点ID"""

    proxy_id: UUID = Field(nullable=False, index=True)
    """代理ID"""

    status_id: UUID = Field(nullable=False, index=True)
    """状态ID"""

    ownerapp_id: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, index=True, nullable=True)
    )
    """所属应用ID"""

    action: RequestAction = Field(default=RequestAction.completions, nullable=False, index=True)
    """日志类型"""

    request_protocol: ProtocolType = Field(
        default=ProtocolType.openai,
        sa_column=Column(
            SAEnum(ProtocolType, name='protocol_type_enum'),
            nullable=False,
            index=True,
        ),
    )
    """北向请求协议类型"""

    model_name: str = Field(sa_column=Column(Text, nullable=True, index=True))
    """模型名称"""

    start_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """时间戳"""

    end_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
    )
    """结束时间戳"""

    first_response_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
        default=None
    )
    """首次响应时间戳"""

    latency: float = Field(default=0.0, nullable=False, index=True)
    """延迟时间，单位秒"""

    stream: bool = Field(default=False, nullable=False, index=True)
    """是否为流式请求"""

    request_data: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True)
    )
    """请求数据"""

    request_tokens: int = Field(default=0, nullable=False)
    """请求令牌数"""

    response_data: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True)
    )
    """响应数据"""

    response_tokens: int = Field(default=0, nullable=False)
    """响应令牌数"""

    total_tokens: int = Field(default=0, nullable=False)
    """总令牌消耗数"""

    cached_tokens: Optional[int] = Field(default=None, nullable=True, index=False)
    """缓存命中令牌数；NULL 表示后端未上报，0 表示上报了未命中"""

    error: bool = Field(default=False,nullable=False, index=True)
    """是否发生错误"""

    abort: bool = Field(default=False, nullable=False, index=True)
    """是否为中止请求"""

    error_message: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True)
    )
    """错误信息"""

    error_stack: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True)
    )
    """错误堆栈"""

    process_id: Optional[str] = Field(
        default_factory=lambda: str(os.getpid()),
        max_length=30,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """处理进程ID"""

    client_ip: Optional[str] = Field(
        max_length=40,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """客户端IP地址"""

    user_id: Optional[str] = Field(
        default=None,
        max_length=100,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """太乙智启后端传递的最终用户ID（X-Taiyi-User-Id）"""

    username: Optional[str] = Field(
        default=None,
        max_length=100,
        sa_column=Column(VARCHAR, nullable=True),
    )
    """太乙智启后端传递的最终用户名（X-Taiyi-Username）"""

    flow_id: Optional[str] = Field(
        default=None,
        max_length=100,
        sa_column=Column(VARCHAR, nullable=True),
    )
    """太乙智启后端传递的Agent/Flow ID（X-Taiyi-Flow-Id）"""

    session_id: Optional[str] = Field(
        default=None,
        max_length=100,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """太乙智启后端传递的会话ID（X-Taiyi-Session-Id）"""

    run_id: Optional[str] = Field(
        default=None,
        max_length=100,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """太乙智启后端传递的Flow执行ID（X-Taiyi-Run-Id）"""

    request_id: Optional[str] = Field(
        default=None,
        max_length=100,
        sa_column=Column(VARCHAR, nullable=True),
    )
    """太乙智启后端传递的单次LLM请求ID（X-Taiyi-Request-Id）"""

    node_api_key_id: Optional[UUID] = Field(default=None, index=True)
    """本次请求使用的节点API密钥记录ID"""

    prefix_fingerprint: Optional[str] = Field(
        default=None,
        max_length=32,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """提示词前缀指纹（system+tools+历史消息的 sha256 前 32 位）"""

    affinity_key_hash: Optional[str] = Field(
        default=None,
        max_length=16,
        sa_column=Column(VARCHAR, index=True, nullable=True),
    )
    """亲和键哈希（sha256 前 16 位），用于按亲和键聚合命中率"""

    affinity_result: Optional[str] = Field(
        default=None,
        max_length=20,
        sa_column=Column(VARCHAR, nullable=True),
    )
    """亲和路由结果：enabled/queue_fallback/disabled/no_affinity_key/no_candidate"""

    __table_args__ = (
        ForeignKeyConstraint(["node_id"], ["openaiapi_nodes.id"], name="openaiapi_nodelogs_node_fkey"),
    )
