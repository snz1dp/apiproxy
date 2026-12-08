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

from datetime import datetime
from enum import Enum
from typing import Optional
from uuid import UUID, uuid4

from openaiproxy.utils.timezone import current_timezone
from sqlalchemy import BigInteger, Enum as SAEnum, ForeignKeyConstraint, Integer, String, UniqueConstraint
from sqlmodel import Column, DateTime, Field, SQLModel, Text

class NodeBase(SQLModel):
    """Node protocol consists of url and status."""

    url: str = Field(sa_column=Column(Text, unique=True, index=True, nullable=False))
    """节点地址"""

    name: str = Field(sa_column=Column(Text, index=True, nullable=True))
    """节点名称"""

    description: Optional[str] = Field(default=None, sa_column=Column(Text, index=False, nullable=True))
    """节点描述"""

class ModelType(Enum):
    """model type enumeration."""

    chat = "chat"

    text_to_speech = "text-to-speech"

    speech_to_text = "speech-to-text"

    image_generation = "image-generation"

    video_generation = "video-generation"

    embeddings = "embeddings"
    
    rerank = "rerank"

    jev = "jev"


class ProtocolType(Enum):
    """Supported upstream protocol types for a node."""

    openai = "openai"

    anthropic = "anthropic"

    both = "both"

class QuotaResetCycle(Enum):
    """节点API密钥配额重置周期。

    none 表示无周期（默认，限额即禁用，保持现状行为）；
    其余值表示限额触发后冻结，到 quota_next_reset_at 自动解冻，
    解冻后按周期逐次前推下一次重置时间。
    """

    none = "none"

    daily = "daily"

    weekly = "weekly"

    monthly = "monthly"

class Node(NodeBase, table=True):
    """OpenAI兼容服务节点"""

    __tablename__ = "openaiapi_nodes"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """节点ID"""

    api_key: Optional[str] = Field(default=None, nullable=True)
    """接口访问API密钥"""

    health_check: Optional[bool] = Field(default=True, nullable=False, index=True)
    """是否启用健康检查"""

    trusted_without_models_endpoint: bool = Field(default=False, nullable=False, index=True)
    """是否信任不提供/v1/models接口的节点"""

    anthropic_cache_enabled: bool = Field(default=False, nullable=False, index=False)
    """是否为该节点启用Anthropic显式缓存断点注入"""

    auto_v1_api: bool = Field(default=True, nullable=False, index=False)
    """是否自动添加/v1前缀到请求路径"""

    protocol_type: ProtocolType = Field(
        default=ProtocolType.openai,
        sa_column=Column(
            SAEnum(ProtocolType, name='protocol_type_enum'),
            nullable=False,
            index=True,
        ),
    )
    """节点支持的协议类型"""

    request_proxy_url: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )
    """下游请求使用的代理地址"""

    created_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """创建时间"""

    create_user: Optional[str] = Field(default=None, nullable=True)
    """创建用户"""

    updated_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default_factory=lambda: datetime.now(current_timezone())
    )
    """最后修改时间"""

    modify_user: Optional[str] = Field(default=None, nullable=True)
    """最后修改用户"""

    expired_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default=None
    )
    """过期时间"""

    enabled: Optional[bool] = Field(default=True, nullable=True, index=True)
    """是否启用"""

    reason: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    """节点不可用原因"""


class NodeApiKey(SQLModel, table=True):
    """节点独立API密钥记录.

    同一节点可配置多个API密钥，按 priority 加权随机选择使用。
    支持到期时间、启用/禁用、最大Tokens用量与自动禁用溯源。
    """

    __tablename__ = "openaiapi_node_apikeys"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """记录ID"""

    node_id: UUID = Field(nullable=False, index=True)
    """关联节点ID"""

    name: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    """密钥名称/备注"""

    api_key: str = Field(sa_column=Column(Text, nullable=False))
    """加密存储的API密钥"""

    api_key_hash: str = Field(
        max_length=64,
        sa_column=Column(String(64), nullable=False, index=True),
    )
    """SHA256哈希，用于 upsert 查找"""

    priority: int = Field(
        default=1,
        sa_column=Column(Integer, nullable=False, server_default='1'),
    )
    """优先级权重（正整数，越大越优先，0表示不参与选择）"""

    max_tokens: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, nullable=True),
    )
    """最大使用Tokens数，NULL表示不限制"""

    tokens_used: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """已使用Tokens数"""

    enabled: bool = Field(default=True, nullable=False, index=True)
    """是否启用"""

    expires_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default=None,
    )
    """到期时间，NULL表示永不过期"""

    disabled_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default=None,
    )
    """自动禁用时间（手动禁用不记录）"""

    disable_reason: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )
    """自动禁用原因"""

    quota_reset_cycle: QuotaResetCycle = Field(
        default=QuotaResetCycle.none,
        sa_column=Column(
            SAEnum(
                QuotaResetCycle,
                values_callable=lambda enum_cls: [item.value for item in enum_cls],
                name='quotaresetcycle',
            ),
            nullable=False,
            index=True,
            server_default=QuotaResetCycle.none.value,
        ),
    )
    """配额重置周期；none表示无周期（限额即禁用），其余值限额后冻结至下次重置时间"""

    quota_next_reset_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
        default=None,
    )
    """下一次配额重置时间；quota_reset_cycle非none时必填，由用户按厂商控制台填写"""

    frozen_until: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
        default=None,
    )
    """冻结截止时间，NULL表示未冻结；到期由刷新循环自动解冻"""

    frozen_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default=None,
    )
    """冻结发生时间"""

    freeze_reason: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )
    """冻结原因（下游限额错误原文或本地超额描述）"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """更新时间"""

    __table_args__ = (
        UniqueConstraint('node_id', 'api_key_hash', name='uix_openaiapi_node_apikeys_node_hash'),
        ForeignKeyConstraint(['node_id'], ['openaiapi_nodes.id'], name='openaiapi_node_apikeys_node_fkey'),
    )

class NodeModel(SQLModel, table=True):
    """OpenAI兼容服务节点模型"""

    __tablename__ = "openaiapi_models"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """映射ID"""

    node_id: UUID = Field(nullable=False, index=True)
    """节点ID"""

    model_name: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """模型名称"""

    model_type: ModelType = Field(
        default=ModelType.chat,
        sa_column=Column(
            SAEnum(
                ModelType,
                values_callable=lambda enum_cls: [item.value for item in enum_cls],
                name='modeltype',
            ),
            nullable=False,
            index=True,
        ),
    )
    """模型类型"""

    enabled: Optional[bool] = Field(default=True, nullable=True, index=True)
    """是否启用"""

    __table_args__ = (
        UniqueConstraint('node_id', 'model_name', "model_type", name='uix_openaiapi_node_models_type'),
        ForeignKeyConstraint(["node_id"], ["openaiapi_nodes.id"], name="openaiapi_node_models_node_fkey"),
    )


class NodeModelQuota(SQLModel, table=True):
    """节点模型配额信息."""

    __tablename__ = "openaiapi_model_quotas"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """配额记录ID"""

    node_model_id: UUID = Field(nullable=False, index=True)
    """关联的节点模型ID"""

    order_id: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True, index=True)
    )
    """外部订单ID，用于标识配额来源"""

    call_limit: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, nullable=True)
    )
    """允许的最大调用次数，空值表示不限"""

    call_used: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """已使用的调用次数"""

    prompt_tokens_limit: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, nullable=True)
    )
    """允许的输入Tokens配额，空值表示不限"""

    prompt_tokens_used: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """累计消耗的输入Tokens"""

    completion_tokens_limit: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, nullable=True)
    )
    """允许的输出Tokens配额，空值表示不限"""

    completion_tokens_used: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """累计消耗的输出Tokens"""

    total_tokens_limit: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, nullable=True)
    )
    """允许的总Tokens配额，空值表示不限"""

    total_tokens_used: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """累计消耗的总Tokens"""

    last_reset_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default=None,
    )
    """上一次配额重置时间"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """更新时间"""

    expired_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True),
        default=None,
    )
    """过期时间"""

    __table_args__ = (
        UniqueConstraint(
            'node_model_id',
            'order_id',
            name='uix_openaiapi_model_quota_model_order'
        ),
        ForeignKeyConstraint(
            ['node_model_id'], ['openaiapi_models.id'],
            name='openaiapi_model_quota_model_fkey'
        ),
    )


class NodeModelQuotaUsage(SQLModel, table=True):
    """节点模型配额使用记录."""

    __tablename__ = "openaiapi_model_quota_usage"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """使用记录ID"""

    quota_id: UUID = Field(nullable=False, index=True)
    """关联的配额记录ID"""

    node_id: UUID = Field(nullable=False, index=True)
    """关联的节点ID"""

    node_model_id: UUID = Field(nullable=False, index=True)
    """关联的节点模型ID"""

    proxy_id: Optional[UUID] = Field(default=None, index=True)
    """关联的代理ID"""

    nodelog_id: Optional[UUID] = Field(default=None, index=True)
    """关联的节点请求日志ID"""

    ownerapp_id: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True, index=True)
    )
    """所属应用ID"""

    request_action: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True, index=True)
    )
    """请求类型"""

    call_count: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """本次记录消耗的调用次数"""

    request_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """本次记录消耗的输入Tokens"""

    response_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """本次记录消耗的输出Tokens"""

    total_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """本次记录消耗的总Tokens"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """更新时间"""

    __table_args__ = (
        ForeignKeyConstraint(['quota_id'], ['openaiapi_model_quotas.id'], name='openaiapi_model_quota_usage_quota_fkey'),
        ForeignKeyConstraint(['node_id'], ['openaiapi_nodes.id'], name='openaiapi_model_quota_usage_node_fkey'),
        ForeignKeyConstraint(['node_model_id'], ['openaiapi_models.id'], name='openaiapi_model_quota_usage_model_fkey'),
        ForeignKeyConstraint(['proxy_id'], ['openaiapi_proxy.id'], name='openaiapi_model_quota_usage_proxy_fkey'),
        ForeignKeyConstraint(['nodelog_id'], ['openaiapi_nodelogs.id'], name='openaiapi_model_quota_usage_log_fkey'),
    )


class AppMonthlyModelUsage(SQLModel, table=True):
    """应用每月模型用量聚合记录。"""

    __tablename__ = "openaiapi_app_monthly_usage"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """月度聚合记录ID"""

    ownerapp_id: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """所属应用ID"""

    model_name: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """模型名称"""

    month_start: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """聚合月份起始时间（每月1号00:00）"""

    call_count: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """调用次数"""

    request_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """输入Tokens总量"""

    response_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """输出Tokens总量"""

    total_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """总Tokens"""

    cached_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """缓存命中Tokens总量"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """更新时间"""

    __table_args__ = (
        UniqueConstraint(
            'ownerapp_id',
            'model_name',
            'month_start',
            name='uix_openaiapi_app_monthly_usage_unique',
        ),
    )


class AppDailyModelUsage(SQLModel, table=True):
    """应用每日模型用量聚合记录。"""

    __tablename__ = "openaiapi_app_daily_usage"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """日度聚合记录ID"""

    ownerapp_id: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """所属应用ID"""

    model_name: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """模型名称"""

    day_start: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """聚合日期起始时间（当天00:00）"""

    call_count: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """调用次数"""

    request_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """输入Tokens总量"""

    response_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """输出Tokens总量"""

    total_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """总Tokens"""

    cached_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """缓存命中Tokens总量"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """更新时间"""

    __table_args__ = (
        UniqueConstraint(
            'ownerapp_id',
            'model_name',
            'day_start',
            name='uix_openaiapi_app_daily_usage_unique',
        ),
    )


class AppWeeklyModelUsage(SQLModel, table=True):
    """应用每周模型用量聚合记录。"""

    __tablename__ = "openaiapi_app_weekly_usage"

    id: UUID = Field(default_factory=uuid4, primary_key=True, nullable=False)
    """周度聚合记录ID"""

    ownerapp_id: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """所属应用ID"""

    model_name: str = Field(sa_column=Column(Text, nullable=False, index=True))
    """模型名称"""

    week_start: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """聚合周起始时间（周一00:00）"""

    call_count: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """调用次数"""

    request_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """输入Tokens总量"""

    response_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """输出Tokens总量"""

    total_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """总Tokens"""

    cached_tokens: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default='0'),
    )
    """缓存命中Tokens总量"""

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """创建时间"""

    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        default_factory=lambda: datetime.now(current_timezone()),
    )
    """更新时间"""

    __table_args__ = (
        UniqueConstraint(
            'ownerapp_id',
            'model_name',
            'week_start',
            name='uix_openaiapi_app_weekly_usage_unique',
        ),
    )
