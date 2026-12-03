# apiproxy 内置 tiktoken 词表（离线估算）计划

## 背景与根因

12-03 在 94 复现：安装器 init_data 保存 text_embedding_config 触发 backend 探针 →
apiproxy `/v1/embeddings` handler 内同步 tiktoken 估算 → `cl100k_base` 词表缺失 →
tiktoken 从 `openaipublic.blob.core.windows.net` 下载；94 处于半通网络（DNS 通、
TCP 握手成功、数据被黑洞），且 tiktoken 内部 `requests.get` 无超时 → worker 事件循环
永久挂死，安装器 2 分钟超时。完全隔离环境下 DNS 秒级失败 → 异常被捕获 → `len//4`
兜底，因此历史内网部署从未暴露该缺陷。

tiktoken 自 2025-11-10（`ca8fdf4`）引入 apiproxy，聊天主链路同样无条件估算
（`completions.py:864-865`），且失败不缓存（`completions.py:138-151`）、每次请求
重试下载。任何目标机网络形态变化（隔离 → 半通）都会复发，不限知识库场景。

后端 taiyiflow 已有成熟先例：`utils/tiktoken_utils.py` 随包分发词表 +
`TIKTOKEN_CACHE_DIR`，API 与 worker 进程均零网络。

## 目标

apiproxy 镜像内置全部 tiktoken 词表文件，运行期估算零外网依赖；任何网络形态下
不再可能因词表下载悬挂。

## 方案（选项 A：内置词表）

1. 新增 `src/apiproxy/openaiproxy/tiktoken/` 目录，从 taiyiflow
   `src/backend/base/taiyiflow/tiktoken/` 原样复制 6 个文件（字节级一致）并附带
   `.gitattributes`（`* binary`，防 Windows autocrlf 污染词表）：

   | 文件名（sha1 of blob URL） | 对应资源 | 大小 |
   |---|---|---|
   | `9b5ad71b2ce5302211f9c61530b329a4922fc6a4` | cl100k_base.tiktoken | 1.68MB |
   | `fb374d419588a4632f3f557e76b4b70aebbca790` | o200k_base.tiktoken | 3.6MB |
   | `ec7223a39ce59f226a68acc30dc1af2788490e15` | p50k_base.tiktoken | 836KB |
   | `0ea1e91bbb3a60f729a8dc8f777fd2fc07cd8df4` | r50k_base.tiktoken | 835KB |
   | `6d1cbeee0f20b3d9449abfede4726ed8212e3aee` | gpt2 vocab.bpe | 456KB |
   | `6c7ea1a7e38e3a7f062df639a5b80947f075ffe6` | gpt2 encoder.json | 1MB |

   完整性依据：上述 6 个文件覆盖 tiktoken 0.12 全部需下载的编码资源（已验证与官方
   URL 的 sha1 一一吻合）；`p50k_edit`、`o200k_harmony` 复用既有文件，无独立下载。
   打包依据：hatch wheel `packages=["."]` 默认包含包内非 Python 文件（既有
   alembic.ini 同机制）；`uv sync --no-editable` 将 wheel 装入 venv，词表随镜像分发。

2. `src/apiproxy/openaiproxy/__init__.py` 导入期**强制**设置 `TIKTOKEN_CACHE_DIR`
   指向包内目录（与 taiyiflow 强制口径一致，避免外部环境变量把缓存带回可联网路径；
   加注释说明原因）。所有 worker/脚本导入任一 `openaiproxy` 子模块即生效。

3. 不改三个 handler（embeddings/completions/rerank）的估算逻辑。不单独采用选项 B
   （禁下载 + 即时回退）：tiktoken 无超时参数、无法可靠禁下载，且丢失估算精度；
   A 完成后下载路径不存在，B 无必要。

4. 本次不为估算加 `asyncio.to_thread`：词表本地化后阻塞来源消失；防御未来新增
   编码的加固另行考虑。

## 测试

1. 新增 `src/apiproxy/tests/unit/test_tiktoken_bundle.py`：
   - import `openaiproxy` 后 `TIKTOKEN_CACHE_DIR` 指向包内 `tiktoken` 目录且 6 文件存在；
   - `tiktoken.get_encoding` 对 cl100k_base / o200k_base / p50k_base / r50k_base / gpt2
     及 `encoding_for_model("gpt-4o")` 全部可 encode；
   - socket 屏蔽（monkeypatch）下仍通过，证明零网络。
2. 镜像级验证（构建后）：
   - `docker run --rm --network none <image> python -c "..."` 跑全量编码 + encode；
   - 容器启动（start.sh）与既有健康检查正常。
3. 回归：apiproxy 既有 pytest 用例中与 api/v1 相关的部分。

## 交付链

- apiproxy `pyproject.toml` 版本 1.1.0 → 1.1.1，构建
  `snz1.cn/taiyiflow/apiproxy:1.1.1`。
- 按介质制作流程重做介质（apiproxy 镜像 tar + manifest 更新）。
- 安装器无代码改动。
- 94 不动；现场热更新另行批准。

## 关联事项（不在本计划内）

- taiyiflow backend 探针：`openai_embeddings_documents` 显式传
  `request_timeout=timeout`，修复 openai SDK `is_given(None)` 导致的超时失效；
  同步探针加 `asyncio.to_thread`（另立计划）。
- 估算线程池化加固（可选）。

## 验收

- 断网镜像内全量编码 encode 通过、容器启动正常；
- 黑洞网络模拟（hosts 指向不可达地址）下 embeddings 估算与 init_data 探针快速
  通过、不再悬挂；
- 计划与实现一起提交。
