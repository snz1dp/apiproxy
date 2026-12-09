"""GET /models 跨节点模型目录端点集成测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import delete

from openaiproxy.api.utils import check_api_key
from openaiproxy.services.database.models.app.model import AppModelAccessPolicy
from openaiproxy.services.database.models.node.model import Node, NodeModel
from openaiproxy.services.deps import get_async_session


@pytest.fixture
async def catalog_client(session):
    """构造挂载真实数据库会话的测试客户端，并清理测试数据。"""
    from openaiproxy.main import setup_app

    async def override_session():
        yield session

    async def override_api_key():
        return None

    app = setup_app(backend_only=True)
    app.dependency_overrides[get_async_session] = override_session
    app.dependency_overrides[check_api_key] = override_api_key

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client, session
    finally:
        app.dependency_overrides.clear()
        await session.rollback()
        await session.exec(delete(AppModelAccessPolicy))
        await session.commit()


async def _seed_catalog_data(session):
    """创建两个节点、三个模型，返回 (models, ownerapp_id)。"""
    unique_suffix = uuid4().hex[:8]
    ownerapp_id = f"catalog-api-app-{unique_suffix}"

    node_a = Node(url=f"http://catalog-api-a-{unique_suffix}.example.com", name=f"API节点A-{unique_suffix}")
    node_b = Node(url=f"http://catalog-api-b-{unique_suffix}.example.com", name=f"API节点B-{unique_suffix}")
    session.add(node_a)
    session.add(node_b)
    await session.flush()

    model_a_gpt = NodeModel(node_id=node_a.id, model_name=f"gpt-api-{unique_suffix}", model_type="chat")
    model_b_gpt = NodeModel(node_id=node_b.id, model_name=f"gpt-api-{unique_suffix}", model_type="chat")
    model_a_embed = NodeModel(
        node_id=node_a.id,
        model_name=f"embed-api-{unique_suffix}",
        model_type="embeddings",
    )
    session.add(model_a_gpt)
    session.add(model_b_gpt)
    session.add(model_a_embed)
    await session.commit()
    return {
        "a_gpt": model_a_gpt,
        "b_gpt": model_b_gpt,
        "a_embed": model_a_embed,
        "node_a": node_a,
        "node_b": node_b,
    }, ownerapp_id


@pytest.mark.asyncio
async def test_models_endpoint_keyword_pagination_and_node_name(catalog_client):
    """关键字过滤跨节点命中，返回 node_name 与节点模型ID，total 为过滤后总数。"""
    client, session = catalog_client
    models, _ = await _seed_catalog_data(session)
    keyword = models["a_gpt"].model_name

    resp = await client.get("/models", params={"model_name": keyword, "limit": 1, "offset": 0})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] == 2
    assert len(payload["data"]) == 1

    first_item = payload["data"][0]
    assert first_item["id"] in {str(models["a_gpt"].id), str(models["b_gpt"].id)}
    assert first_item["model_name"] == keyword
    assert first_item["node_name"] in {models["node_a"].name, models["node_b"].name}

    # 第二页应返回另一条记录
    resp_page2 = await client.get("/models", params={"model_name": keyword, "limit": 1, "offset": 1})
    assert resp_page2.status_code == 200
    second_item = resp_page2.json()["data"][0]
    assert second_item["id"] != first_item["id"]


@pytest.mark.asyncio
async def test_models_endpoint_ownerapp_without_policy(catalog_client):
    """无准入策略时不限制，返回全部模型（与调用记录无关）。"""
    client, session = catalog_client
    models, ownerapp_id = await _seed_catalog_data(session)
    keyword_suffix = models["a_gpt"].model_name.split("gpt-api-")[-1]

    resp = await client.get(
        "/models",
        params={"ownerapp_id": ownerapp_id, "model_name": f"api-{keyword_suffix}", "limit": 100},
    )
    assert resp.status_code == 200
    payload = resp.json()
    returned_ids = {item["id"] for item in payload["data"]}
    assert returned_ids == {
        str(models["a_gpt"].id),
        str(models["b_gpt"].id),
        str(models["a_embed"].id),
    }
    assert payload["total"] == 3


@pytest.mark.asyncio
async def test_models_endpoint_ownerapp_with_policy_intersection(catalog_client):
    """有准入策略时先限定准入模型，再叠加关键字过滤（不依赖调用记录）。"""
    client, session = catalog_client
    models, ownerapp_id = await _seed_catalog_data(session)

    # 准入策略只放行 gpt 模型（两个节点同名均在白名单内）
    policy = AppModelAccessPolicy(
        ownerapp_id=ownerapp_id,
        allowed_models=[models["a_gpt"].model_name],
    )
    session.add(policy)
    await session.commit()

    resp = await client.get(
        "/models",
        params={
            "ownerapp_id": ownerapp_id,
            "model_name": models["a_gpt"].model_name,
            "limit": 100,
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    # 白名单放行两个节点的同名 gpt 模型，即使应用从未调用过也应返回
    assert payload["total"] == 2
    assert {item["id"] for item in payload["data"]} == {
        str(models["a_gpt"].id),
        str(models["b_gpt"].id),
    }

    # 关键字命中白名单外的模型时应返回空
    resp_embed = await client.get(
        "/models",
        params={
            "ownerapp_id": ownerapp_id,
            "model_name": models["a_embed"].model_name,
        },
    )
    assert resp_embed.status_code == 200
    assert resp_embed.json()["total"] == 0
    assert resp_embed.json()["data"] == []


@pytest.mark.asyncio
async def test_models_endpoint_multi_ownerapp_union(catalog_client):
    """多选应用时返回各应用准入模型的并集，再叠加关键字过滤。"""
    client, session = catalog_client
    models, ownerapp_id = await _seed_catalog_data(session)
    second_ownerapp_id = f"{ownerapp_id}-second"

    # 应用1只准入 gpt，应用2只准入 embeddings
    session.add(
        AppModelAccessPolicy(
            ownerapp_id=ownerapp_id,
            allowed_models=[models["a_gpt"].model_name],
        )
    )
    session.add(
        AppModelAccessPolicy(
            ownerapp_id=second_ownerapp_id,
            allowed_models=[models["a_embed"].model_name],
        )
    )
    await session.commit()
    keyword_suffix = models["a_gpt"].model_name.split("gpt-api-")[-1]

    resp = await client.get(
        "/models",
        params=[
            ("ownerapp_id", ownerapp_id),
            ("ownerapp_id", second_ownerapp_id),
            ("model_name", f"api-{keyword_suffix}"),
            ("limit", "100"),
        ],
    )
    assert resp.status_code == 200
    payload = resp.json()
    # 并集：两个节点的同名 gpt + embeddings 共 3 条
    assert payload["total"] == 3
    assert {item["id"] for item in payload["data"]} == {
        str(models["a_gpt"].id),
        str(models["b_gpt"].id),
        str(models["a_embed"].id),
    }


@pytest.mark.asyncio
async def test_models_endpoint_multi_ownerapp_unrestricted_wins(catalog_client):
    """多选中任一应用无策略（不限制）时，整体不限制返回全部模型。"""
    client, session = catalog_client
    models, ownerapp_id = await _seed_catalog_data(session)
    unrestricted_ownerapp_id = f"{ownerapp_id}-no-policy"

    session.add(
        AppModelAccessPolicy(
            ownerapp_id=ownerapp_id,
            allowed_models=[models["a_gpt"].model_name],
        )
    )
    await session.commit()
    keyword_suffix = models["a_gpt"].model_name.split("gpt-api-")[-1]

    resp = await client.get(
        "/models",
        params=[
            ("ownerapp_id", ownerapp_id),
            ("ownerapp_id", unrestricted_ownerapp_id),
            ("model_name", f"api-{keyword_suffix}"),
            ("limit", "100"),
        ],
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] == 3


@pytest.mark.asyncio
async def test_models_endpoint_multi_ownerapp_dedup_and_empty_policy(catalog_client):
    """重复应用ID应去重；白名单为空的应用视为不限制。"""
    client, session = catalog_client
    models, ownerapp_id = await _seed_catalog_data(session)
    empty_policy_ownerapp_id = f"{ownerapp_id}-empty"

    session.add(
        AppModelAccessPolicy(
            ownerapp_id=ownerapp_id,
            allowed_models=[models["a_gpt"].model_name],
        )
    )
    # 白名单为空列表 → 归一化为不限制
    session.add(
        AppModelAccessPolicy(
            ownerapp_id=empty_policy_ownerapp_id,
            allowed_models=[],
        )
    )
    await session.commit()
    keyword_suffix = models["a_gpt"].model_name.split("gpt-api-")[-1]

    # 同一应用重复传参：结果与单选一致（只命中白名单内 gpt）
    resp_dup = await client.get(
        "/models",
        params=[
            ("ownerapp_id", ownerapp_id),
            ("ownerapp_id", ownerapp_id),
            ("model_name", f"api-{keyword_suffix}"),
            ("limit", "100"),
        ],
    )
    assert resp_dup.status_code == 200
    assert resp_dup.json()["total"] == 2

    # 加入空白名单应用：整体不限制
    resp_empty = await client.get(
        "/models",
        params=[
            ("ownerapp_id", ownerapp_id),
            ("ownerapp_id", empty_policy_ownerapp_id),
            ("model_name", f"api-{keyword_suffix}"),
            ("limit", "100"),
        ],
    )
    assert resp_empty.status_code == 200
    assert resp_empty.json()["total"] == 3