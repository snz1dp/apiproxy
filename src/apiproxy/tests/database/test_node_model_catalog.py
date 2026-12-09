"""跨节点模型目录查询（select/count_node_model_catalog）单元测试。"""

from uuid import uuid4

from sqlmodel.ext.asyncio.session import AsyncSession

from openaiproxy.services.database.models.node.crud import (
    count_node_model_catalog,
    select_node_model_catalog,
)
from openaiproxy.services.database.models.node.model import Node, NodeModel


async def _create_catalog_fixture(session: AsyncSession):
    """创建两个节点及若干模型。

    Returns:
        (node_a, node_b, models字典) 元组。
    """
    unique_suffix = uuid4().hex[:8]

    node_a = Node(url=f"http://catalog-a-{unique_suffix}.example.com", name=f"节点A-{unique_suffix}")
    node_b = Node(url=f"http://catalog-b-{unique_suffix}.example.com", name=f"节点B-{unique_suffix}")
    session.add(node_a)
    session.add(node_b)
    await session.flush()

    # 两个节点各挂一个同名模型，验证跨节点返回与节点名称关联
    model_a_gpt = NodeModel(node_id=node_a.id, model_name=f"gpt-cat-{unique_suffix}", model_type="chat")
    model_b_gpt = NodeModel(node_id=node_b.id, model_name=f"gpt-cat-{unique_suffix}", model_type="chat")
    model_a_embed = NodeModel(
        node_id=node_a.id,
        model_name=f"embed-cat-{unique_suffix}",
        model_type="embeddings",
        enabled=False,
    )
    session.add(model_a_gpt)
    session.add(model_b_gpt)
    session.add(model_a_embed)
    await session.commit()

    models = {
        "a_gpt": model_a_gpt,
        "b_gpt": model_b_gpt,
        "a_embed": model_a_embed,
    }
    return node_a, node_b, models


async def test_catalog_keyword_filter_and_node_name(session: AsyncSession):
    """关键字模糊匹配应跨节点命中，并携带各自节点名称。"""
    node_a, node_b, models = await _create_catalog_fixture(session)
    keyword = models["a_gpt"].model_name

    rows = await select_node_model_catalog(model_name=keyword, session=session)
    total = await count_node_model_catalog(model_name=keyword, session=session)

    assert total == 2
    assert len(rows) == 2
    node_name_by_model_id = {row[0].id: row[1] for row in rows}
    assert node_name_by_model_id[models["a_gpt"].id] == node_a.name
    assert node_name_by_model_id[models["b_gpt"].id] == node_b.name


async def test_catalog_allowed_models_intersect_other_filters(session: AsyncSession):
    """准入白名单应与关键字等其它过滤条件取交集。"""
    _, _, models = await _create_catalog_fixture(session)
    unique_suffix = models["a_gpt"].model_name.split("gpt-cat-")[-1]

    # 白名单只放行 gpt 模型：关键字命中全部模型时 embeddings 模型应被排除
    rows = await select_node_model_catalog(
        model_name=f"cat-{unique_suffix}",
        model_names=[models["a_gpt"].model_name],
        session=session,
    )
    total = await count_node_model_catalog(
        model_name=f"cat-{unique_suffix}",
        model_names=[models["a_gpt"].model_name],
        session=session,
    )
    assert total == 2
    assert {row[0].id for row in rows} == {models["a_gpt"].id, models["b_gpt"].id}


async def test_catalog_enabled_and_pagination(session: AsyncSession):
    """enabled 过滤与服务端分页应生效，total 为过滤后的总数。"""
    _, _, models = await _create_catalog_fixture(session)
    keyword = models["a_gpt"].model_name
    unique_suffix = keyword.split("gpt-cat-")[-1]

    # enabled=False 只命中 embeddings 模型
    disabled_rows = await select_node_model_catalog(
        model_name=f"cat-{unique_suffix}",
        enabled=False,
        session=session,
    )
    assert [row[0].id for row in disabled_rows] == [models["a_embed"].id]

    # 分页：limit=1 时本页 1 条，total 仍为过滤后的 2
    first_page = await select_node_model_catalog(
        model_name=keyword,
        offset=0,
        limit=1,
        session=session,
    )
    second_page = await select_node_model_catalog(
        model_name=keyword,
        offset=1,
        limit=1,
        session=session,
    )
    total = await count_node_model_catalog(model_name=keyword, session=session)
    assert total == 2
    assert len(first_page) == 1
    assert len(second_page) == 1
    assert first_page[0][0].id != second_page[0][0].id