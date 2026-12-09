# 实施计划：按提示词前缀的亲和路由（复用后端缓存）

> 状态：**批次 1 已实施并提交（2026-12-08，feat/cache-affinity-routing 分支 3bb112e）；批次 2 已实施并提交（2026-12-08，同分支 d03bdab）；批次 3 已实施（2026-12-08，同分支，随本提交入库；单元 10 项 + 集成 7 项测试全部通过），真实联调验收通过：kimi-k3 同请求体第二次非流式与流式请求 cache_read_input_tokens=3072>0，日志 cached_tokens 与命中率统计正确落库**（2026-12-07 用户拍板全部决策点，结论见第七节）
> 来源：2026-12-07 会话（llama.cpp 槽位 KV 缓存复用调研，扩展为多后端通用设计）
> 补充联调记录（2026-12-08，未提交）：批次 1 亲和路由真实验证通过——Qwen4-35B-A3B 双节点（NeekerDGXSpark/ai），开启 APIPROXY_AFFINITY_ROUTING_ENABLED 后，同会话 4 次稳定落同一节点且 affinity_key_hash 一致、affinity_result=enabled；无会话头时纯前缀亲和同样稳定；8 个不同会话按哈希环分布到两节点（6:2）。过载回退（queue_fallback）未做真实压测。另经 A/B 对照证实：Moonshot anthropic 端点为自动前缀缓存，cache_read 命中不能作为批次 3 注入生效的证据，注入对上游行为的影响需严格缓存后端或线上抓包进一步验证。多轮联合压测（2026-12-08，并发≤10，阈值 0，4 worker）：非流式 5 轮 ×（8 长 + 2 探测）长请求 200 共 39/40、流式 5 轮同构完整收流 38/40（第 3 轮 2 个 ReadTimeout）；20 次探测 affinity_result 全部 enabled、均落 NeekerDGXSpark，queue_fallback 始终未触发；每轮负载期间查库 openaiapi_nodelogs 在途行（end_at IS NULL）均为空，进一步坐实 unfinished 恒 0、回退为死路径，根因是在途日志行未落库，待独立排查。
> 修订：2026-12-07 后端类型识别由“节点刷新时主动探测”改为“首次响应判定并记住”。
> 修订：2026-12-07 按用户提示去掉后端类型识别和缓存档案，所有节点统一处理。
> 修订：2026-12-07 按用户确认改为方案 A：转发依据取“系统提示词前 N 个字 + 工具定义前 N 个字 + 会话标识”，按一致性哈希选节点，不再保存会话与节点的绑定关系。
> 修订：2026-12-07 按用户要求加入 Anthropic 显式缓存：对最终以 Anthropic Messages 格式发出的请求自动加缓存断点。
> 修订：2026-12-07 按用户要求把缓存断点注入改为节点上的开关，由管理员逐个节点决定是否启用。
> 拍板：2026-12-07 D1 选 A（三个批次全部实施），D2 选 B（会话键只认 X-Taiyi-Session-Id）。
> 核心问题：NodeProxyService 选节点只看负载状况，提示词前缀相同的请求会落到不同节点；Anthropic 类后端需要显式缓存断点而 apiproxy 从不添加。两者都导致后端已有的 KV / prompt 缓存难以命中。

## 一、目标与边界

**目标**：在不改变现有调用方式的前提下，让同一会话的多轮请求尽量命中后端已有的缓存，并能度量命中率。

**不做的事**：
- apiproxy 自身不存储、不计算 KV 缓存，只负责把请求发往已有缓存的位置，并补齐 Anthropic 要求的缓存断点。
- 不识别后端类型。
- 不修改、不重排客户端提交的消息历史。
- 不保存系统提示词或工具定义的原文，只保存其哈希值。
- 除 3.5 的缓存断点外，不向请求体添加任何字段。
- 文本补全（/v1/completions）、消息批次（/v1/messages/batches）、token 计数接口不注入缓存断点。文本补全的整个提示词是一条消息，每轮提示词的结尾位置都不同，上一轮写入的缓存对不上。

**各类后端的命中条件**：除 Anthropic 外，主流后端的前缀缓存都是自动触发的。只要新请求的 prompt 前缀与上一轮一致、并且落到上次处理它的那个实例，第二个请求就会自动命中。

| 后端 | 缓存位置 | 触发方式 | 命中的条件 |
|------|----------|----------|------------|
| llama.cpp | 实例内（槽位） | 自动按前缀匹配，缓存被挤出后可由 RAM 缓存恢复 | 落到同一实例 |
| vLLM、SGLang | 实例内 | 自动按前缀匹配 | 落到同一实例 |
| OpenAI 官方 | 厂商侧全局 | 自动（有最小长度要求） | 无额外条件 |
| DeepSeek | 账号级 | 自动 | 无额外条件 |
| Anthropic | 厂商侧全局 | 必须显式 cache_control 断点 | 请求里带断点（见 3.5） |

说明：llama.cpp 一行已按官方 master 源码核实，Anthropic 一行的断点写法已按官方 SDK 核实（见 3.5）；其余各行来自既有知识，实施前须对照各家当前文档核实并回填本表。即便某后端的规则与表中不符，亲和路由也不会影响请求的正确性，只是命中率不提升。

对自动触发的后端，apiproxy 只需要做一件事：**把提示词前缀相同的请求发往同一节点**。对缓存是全局的后端，这样做没有收益也没有害处；对缓存是实例内的后端，这是命中的必要条件。

## 二、现状与证据

| 现状 | 证据 |
|------|------|
| 选节点只按调度策略（random / min_expected_latency / min_observed_latency），无亲和 | src/apiproxy/openaiproxy/services/nodeproxy/service.py:2227（get_node_url） |
| 默认调度策略为 min_expected_latency | src/apiproxy/openaiproxy/services/settings/base.py:118 |
| X-Taiyi-Session-Id、X-App-Sticky 已解析并写入请求上下文，但只用于记日志 | src/apiproxy/openaiproxy/utils/viagateway.py:177、:195；service.py:491、:494 |
| 请求体整体透传，客户端自带的缓存字段会原样到达后端 | src/apiproxy/openaiproxy/api/schemas.py:266（extra='allow'）；completions.py:1206-1213 |
| 对话请求由 OpenAI 格式转成 Anthropic 格式时，只组装固定字段，不带缓存断点 | src/apiproxy/openaiproxy/api/v1/protocol_adapters.py:244-287 |
| 仓库里没有任何添加 cache_control 的代码 | 对 src 目录检索 cache_control 无结果 |
| 命中量只解析 OpenAI 格式的 usage.prompt_tokens_details.cached_tokens | src/apiproxy/openaiproxy/api/v1/completions.py:457-466 |

## 三、设计

### 3.1 统一处理规则

所有节点一视同仁，不区分后端类型：

1. 请求带有亲和键时，在当前可用且支持该模型的节点中，按亲和键做一致性哈希选出一个节点；
2. 该节点排队超过阈值时，放弃亲和，按现有调度策略选节点；
3. 请求没有亲和键时，按现有调度策略选节点。

“可用”的条件与现状相同：节点在线、协议类型匹配、支持该模型、模型配额未耗尽、不在本次重试的排除列表中。

### 3.2 亲和键的组成

亲和键由三部分依次拼接而成，某一部分缺失时跳过：

| 成分 | 取值方式 | 作用 |
|------|----------|------|
| 系统提示词前 N 个字 | OpenAI 格式取 messages 中第一条 system 或 developer 消息；Anthropic 格式取顶层 system；Responses 格式取 instructions；Completions 格式取 prompt 的开头 | 让同一应用的请求发往同一节点，系统提示词的缓存可跨用户复用 |
| 工具定义前 N 个字 | 取请求体顶层的 tools，序列化后取前 N 个字 | 工具定义不同时不再强制发往同一节点 |
| 会话标识 | 取 3.3 的会话键 | 让同一应用的请求按会话分散到不同节点，同一会话仍回到同一节点 |

说明：

- N 按字符计，默认 256，可在设置中调整。取值小更能容忍系统提示词开头的变化，取值大则区分更细。
- 前缀只用于决定发往哪个节点，不要求与后端的缓存边界对齐。
- 三部分都没有的请求没有亲和键，按现有策略选节点。
- 亲和键只在内存中计算，不落库；请求日志只记录它的短哈希。
- 同一请求体必须每次算出同一个亲和键，因此工具定义的序列化顺序和格式要固定。

### 3.3 会话键

会话键只取请求头 X-Taiyi-Session-Id，取值为空时亲和键里不含会话标识。该请求头已在现有流程中解析并写入请求上下文（src/apiproxy/openaiproxy/utils/viagateway.py:177、src/apiproxy/openaiproxy/services/nodeproxy/service.py:491），直接取用，不新增解析。请求体中的 user 和 X-App-Sticky 不作为会话键。

### 3.4 请求体处理

除 3.5 的缓存断点外，请求体不做任何与缓存相关的改动。仅需保证 apiproxy 自身的改写（协议转换、额外参数合并）是确定的，同一输入总是得到同一输出，否则前缀会在 token 层面失配。亲和键一律从客户端提交的原始请求体计算，不受协议转换影响。

### 3.5 Anthropic 显式缓存注入

Anthropic 只有在请求里标了缓存断点时才会缓存。apiproxy 在最终发往后端的请求体是 Anthropic Messages 格式时自动补上断点，客户端和节点都不需要额外配置。

**生效条件**（三条同时满足）：

1. 该节点已开启缓存断点开关（节点配置项，见下文）；
2. 本次请求最终按 Anthropic Messages 格式发给后端，即节点的目标协议为 anthropic；
3. 客户端提交的请求里没有任何 cache_control。客户端自己标了断点时完全不动。

**开关放在节点上**：每个节点有一个“启用 Anthropic 缓存”开关，默认关闭，由管理员在节点配置中打开。选节点时 apiproxy 已经读取了节点的运行时配置，开关状态随同读取，不增加数据库查询。节点的目标协议为 anthropic 且开关关闭时，请求体与改动前完全一致。

**断点位置**（最多 3 个，按提示词中的先后顺序）：

| 位置 | 写法 | 缓存的内容 |
|------|------|------------|
| tools 的最后一个工具 | 在该工具对象上加 cache_control | 工具定义 |
| system 的最后一个内容块 | 在该内容块上加 cache_control | 系统提示词 |
| messages 的最后一条消息的最后一个内容块 | 在该内容块上加 cache_control | 到最后一条消息为止的全部内容 |

断点统一写成 `{"type": "ephemeral"}`，不指定 ttl，使用默认的 5 分钟有效期。system 或消息内容是纯字符串时，先改写为单个文本内容块再加断点，含义不变；空字符串跳过、不产生断点。注入放在协议转换和额外参数合并之后，对最终请求体执行一次（非流式重试循环内每轮各执行一次，见下表说明）。

**接入位置**（仓库里最终请求体为 Anthropic Messages 格式的全部四处；行号为批次 3 实施后的实际位置，2026-12-08 更新）：

| 入口 | 位置 |
|------|------|
| /v1/chat/completions，流式（首次尝试） | src/apiproxy/openaiproxy/api/v1/completions.py:1003-1004 |
| /v1/chat/completions，非流式（含容量耗尽重试循环，每轮重新注入） | src/apiproxy/openaiproxy/api/v1/completions.py:1139-1141 |
| /v1/messages，流式（首次尝试） | src/apiproxy/openaiproxy/api/v1/anthropic.py:358-359 |
| /v1/messages，非流式（含容量耗尽重试循环，每轮重新注入） | src/apiproxy/openaiproxy/api/v1/anthropic.py:485-487 |

说明：非流式路径存在“同节点换密钥 → 换节点”的容量耗尽重试循环，注入放在循环体内、每次组装最终请求体之后执行，开关状态取自本次实际选中的节点（重试到未开启开关的节点时不携带断点）。注入函数为写时复制，不修改客户端原始请求体，重试时从原始请求体重新组装，不会叠加断点。

**规则核实情况**：

| 规则 | 来源 |
|------|------|
| 断点写法为 cache_control，type 为 ephemeral，ttl 可选 5m 或 1h，默认 5m | 已核实，Anthropic 官方 SDK 的类型定义 |
| 响应 usage 中的 cache_read_input_tokens 为命中量，cache_creation_input_tokens 为写入量 | 已核实，同上 |
| 每个请求最多 4 个断点 | 已核实（2026-12-08，Spring AI 官方文档及多个独立来源一致） |
| 可缓存的最小提示词长度随模型不同为 512–4096 token（新模型 512，Sonnet/Opus 4 系 1024，Haiku 3/3.5 2048，Haiku 4.5 4096），不足时不报错、只是不缓存 | 已核实（2026-12-08，platform.claude.com 官方页面搜索摘要 + 实测资料交叉印证；原"1024（部分更高）"表述已修正） |
| 写入按输入单价的 1.25 倍（5m）/ 2 倍（1h）计费，读取按 0.1 倍计费（大多数模型） | 已核实（2026-12-08，platform.claude.com 官方定价页搜索摘要） |
| 缓存有效期在每次命中时重新计算 | 已核实（2026-12-08，code.claude.com 官方文档"每个命中缓存的请求都会重置计时器"） |
| usage.input_tokens 只含最后一个断点之后的未缓存输入，总输入 = input_tokens + cache_read_input_tokens + cache_creation_input_tokens | 已核实（2026-12-08，多个 Anthropic 兼容接口文档与独立来源一致；批次 2 的输入口径据此确认） |

核实方式说明：Anthropic 官方文档在本机所在区域直接访问被拦截（307 跳转 app-unavailable-in-region），2026-12-08 通过搜索引擎返回的官方页面（platform.claude.com、code.claude.com）内容摘要及多个独立来源交叉核对完成。另：官方已新增顶层 cache_control 自动缓存模式（断点自动落在最后一个可缓存块并随对话前移），与显式断点兼容，不影响本计划的 3 断点方案。

### 3.6 观测

- 命中量解析改为兼容多种响应格式，统一写入请求日志现有的 cached_tokens 字段。
- 请求日志新增三个字段：前缀指纹（系统提示词、工具定义、除最后一条以外的消息的哈希）、亲和键哈希、亲和结果（已启用 / 因排队阈值回退 / 未启用及原因）。有了这些才能区分“没有路由回原节点”和“前缀本身变了”两种未命中。
- 按应用、节点、亲和键提供命中率统计。

## 四、实施批次

批次 2 依赖批次 1；批次 3 与前两批互不依赖。三个批次全部实施（D1 已拍板）。

```mermaid
graph LR
    B1["批次1: 亲和路由"] --> B2["批次2: 观测与统计"]
    B3["批次3: Anthropic 显式缓存注入"]
```

### 批次 1：亲和路由

**改动点**
- 新增亲和键计算函数，按 3.2 从原始请求体和请求头计算亲和键。
- get_node_url（service.py:2227）新增可选的亲和键参数，实现 3.1 的一致性哈希选节点。
- 在对话类端点传入亲和键：completions.py:730、:845、:1161，anthropic.py:234、:287、:544、:616，responses.py:156、:410。其余端点（嵌入、图像、音频等）不改。
- 设置项新增亲和开关、前缀长度 N、排队阈值。

**测试**
- 单元测试（亲和键）：系统提示词第 N 个字之后的内容变化时亲和键不变；系统提示词开头变化时亲和键变化；工具定义顺序变化时亲和键变化；工具定义缺失时亲和键只由其余部分决定；会话标识不同时亲和键不同；请求只有 X-Taiyi-Session-Id 请求头或只有系统提示词时均能生成亲和键；没有 X-Taiyi-Session-Id 请求头时亲和键不含会话标识；三部分都没有时没有亲和键。
- 单元测试（选节点）：同一亲和键在节点集合不变时始终选到同一节点；节点下线后只有原本落在该节点的亲和键会改变去向；亲和键对应的节点排队超过阈值时按现有策略选节点；没有亲和键时结果与改动前一致；亲和键对应的节点不支持该模型或配额已耗尽时，在其余可用节点中重新选择。
- 集成测试：模拟三个节点，同一会话多轮请求全部落到同一节点；系统提示词相同、会话不同的请求分散到多个节点。

**验收**
- 开启亲和后，同一会话的多轮请求在节点可用期间全部落在同一节点。
- 关闭亲和时，选节点结果与改动前一致；请求体与改动前逐字节一致。

### 批次 2：观测与统计

**改动点**
- 新增命中量解析函数，依次识别 timings.cache_n、usage.cache_read_input_tokens、usage.prompt_cache_hit_tokens、usage.prompt_tokens_details.cached_tokens，替换 completions.py:457-466 处只认一种格式的逻辑；其余记录 usage 的端点接入同一函数。
- 修正输入 token 的统计：Anthropic 格式的 usage.input_tokens 不含缓存读取和缓存写入的部分，现状直接把它当作输入总量，缓存命中越多统计越少。改为输入总量等于 input_tokens、cache_read_input_tokens、cache_creation_input_tokens 三者之和（此口径已于 2026-12-08 核实，见 3.5 核实表）。
- 请求日志表新增前缀指纹、亲和键哈希、亲和结果三列；Alembic 迁移。
- 请求上下文增加对应字段，在选节点和解析响应时写入。
- 请求日志查询接口与统计接口增加命中率维度。

**测试**
- 四种命中量字段的解析。
- 输入 token 统计：带缓存读取和缓存写入的 usage，输入总量为三者之和；不带缓存的 usage 结果与改动前一致。
- 前缀指纹：仅最后一条消息变化时指纹不变；系统提示词、工具定义或历史消息变化时指纹变化。
- 亲和结果与实际选节点情况一致。
- 命中率统计的分子、分母口径正确（不含未返回命中量的请求）。

**验收**
- 能按应用、节点、亲和键查看命中率，并能通过前缀指纹判断未命中是否由前缀变化引起。

### 批次 3：Anthropic 显式缓存注入（已实施待提交，2026-12-08）

**改动点**（括号内为实际落点，均已实施）
- 新增缓存断点注入函数 `inject_anthropic_cache_breakpoints`（protocol_adapters.py:682），按 3.5 在最终请求体上添加断点；写时复制，不修改原请求体；客户端任意位置已带 cache_control 时原样返回。
- 在 3.5 列出的四处接入（行号见 3.5 接入位置表），均在协议转换和额外参数合并之后调用；非流式重试循环内每轮重新注入，开关随本次选中节点。
- 节点新增 `anthropic_cache_enabled` 开关字段，默认关闭（services/database/models/node/model.py:110）；Alembic 迁移 c9a3e5b7d2f4（down_revision=b8e2f4a6c1d3），database/service.py 的 last_version 已同步更新为 c9a3e5b7d2f4。
- 节点的运行时状态（nodeproxy/schemas.py 的 Status）增加该开关，节点刷新时从数据库读入（nodeproxy/service.py:962）。
- 节点创建、更新与响应的请求模型（api/schemas.py 的 CreateOpenAINode:781、OpenAINodeUpdate:644、OpenAINodeReponse:801）增加该开关；创建走 model_dump 全量落库、更新走 exclude_unset 增量 setattr，均无需改 CRUD。
- 读取节点运行时配置的函数收敛为一处：completions.py 的 `_resolve_node_runtime_config`（:619）把开关状态一并返回，经 `_PreparedProxyAttempt.anthropic_cache_enabled`（:581）传递；anthropic.py 复用 completions.py 的 `_prepare_proxy_attempt`，不再单独读取。

**测试**（已实施，17 项全部通过，2026-12-08）
- 单元测试（tests/unit/test_cache_breakpoint_injection.py，10 项）：无 cache_control 的请求按 3.5 加上最多 3 个断点且位置正确；缺少 tools 或 system 时不加对应断点；system/消息内容为字符串时改写为文本内容块并加断点，文本内容不变；空字符串内容跳过；客户端在任意位置（含 tools）已带 cache_control 时原对象返回；不修改原请求体；非 dict 输入原样返回。
- 集成测试（tests/api/test_anthropic_cache_injection.py，7 项）：/v1/messages 与 /v1/chat/completions 发往开启开关的 anthropic 节点时最终请求体带 3 个断点；开关关闭时请求体与客户端提交一致；目标协议为 openai 时不注入；客户端自带 cache_control 时不注入；容量耗尽重试换到关闭开关的节点后不携带断点。
- 未覆盖（需真实后端联调）：同一会话第二个请求响应中 cache_read_input_tokens 大于 0——桩服务无法模拟厂商侧缓存，留待实际 anthropic 节点验收。

**验收**
- 节点开启开关后，发往该节点的对话请求从第二个请求起命中缓存。（待真实 anthropic 节点联调确认）
- 节点未开启开关时，请求体与改动前逐字节一致。（集成测试已验证）

### 批次 4：llama.cpp timings token 统计修复（2026-12-09，用户确认实施）

**已确认口径**
- 实测响应只有 `timings`、没有 `usage` 时，现状将 `cache_n` 写入 `cached_tokens`，但 `request_tokens` 仍保留入口的 tiktoken/cl100k_base 估算，导致缓存命中量大于输入量。
- `usage.prompt_tokens` / `input_tokens` 等真实用量优先；缺失时以 `cache_n + prompt_n` 作为输入总量，以 `predicted_n` 作为输出量，均覆盖本地估算。
- `cached_tokens` 继续取 `cache_n`，不重复加减；`total_tokens` 始终保持 `request_tokens + response_tokens`。
- 补充口径（2026-12-09 用户确认）：只有 `cache_n`、缺少有效 `prompt_n` 时不得采用该缓存量，避免再次形成缓存大于输入；此时可回退到 `usage` 的缓存字段，否则记为未上报。

**改动与测试**
- 在共享响应解析函数中补齐 llama.cpp `timings.prompt_n`、`predicted_n`，并记录用量来源，避免流式后到的 timings 覆盖已上报的 usage。
- 使用实测数值（cache_n=86730、prompt_n=266、predicted_n=541）验证 request=86996、cached=86730、response=541、total=87537。
- 覆盖 usage 优先、0 值、字段缺失及无 usage 兜底；回归现有 token 恒等式与缓存观测测试。

**实施结果（2026-12-09）**：共享解析函数已补齐 timings 输入/输出统计，缺少 prompt_n 时不采用 cache_n；chat 流式与非流式端点均按实测值验证通过，缓存观测、token 恒等式及 completions/responses/anthropic 相关回归共 76 项全部通过。

## 五、回退方案

- 关闭亲和开关，或关闭节点上的“启用 Anthropic 缓存”开关，即恢复现有行为，不需要回滚代码。
- 新增的数据库字段均可为空或有默认值，回滚版本后不影响读写。

## 六、风险提示

- **负载集中**：会话键只认 X-Taiyi-Session-Id，请求没带这个请求头时亲和键里没有会话标识，同一应用的所有用户会发往同一个节点。缓解：接入方在请求头里带 X-Taiyi-Session-Id；排队超过阈值时放弃亲和；上线后若负载仍明显不均，再考虑其他分散办法。
- **系统提示词开头会变化**：开头带有当前时间、用户名等内容的请求，每次算出的亲和键都不同，等于没有亲和。缓解：调小前缀长度 N；或在接入方把可变内容移到系统提示词末尾。
- **只保证前缀部分的缓存**：不同会话在系统提示词和工具定义之后的历史不同，这部分不会命中。
- **节点地址背后有多个实例**：若节点地址指向的是负载均衡后的多个 llama.cpp 实例，apiproxy 的节点级亲和无法保证落到同一实例，命中率无法提升。这种情况需要把各实例登记为独立节点。
- **多实例部署的 apiproxy**：亲和键不依赖本进程状态，各实例对同一请求会算出同一个节点。仅当各实例看到的可用节点集合暂时不一致时，才可能选到不同节点，不影响正确性。
- **前缀变化导致未命中**：客户端若在历史消息中间插入内容、改动系统提示词或调整工具定义顺序，即使路由回原节点也不会命中。前缀指纹用于定位这类情况，属于客户端侧问题，apiproxy 不处理。
- **缓存写入有成本**：节点开启开关后，发往该节点的每个对话请求都会写缓存，写入按高于普通输入的价格计费。只发一轮就结束的对话没有机会命中，这部分多付的费用无法收回；提示词短于最小可缓存长度的请求不会写缓存，也不产生写入费用。
- **缓存会过期**：两轮请求间隔超过有效期后缓存失效，下一轮要重新写入。
- **其他兼容 Anthropic 协议的后端**：节点的目标协议为 anthropic，不代表后端一定是 Anthropic 官方。其他厂商可能忽略断点（不生效但无害），也可能拒绝带断点的请求。出现后一种情况时，关闭该节点的开关即可，不影响其他节点。

## 七、决策点（均已拍板）

| 编号 | 决策点 | 选项 | 结论 |
|------|--------|------|------|
| D1 | 实施范围 | A 批次 1、2、3；B 批次 1、2；C 仅批次 1 | 已拍板（2026-12-07）：A，三个批次全部实施。批次 3 的前置条件（3.5 规则核实）已于 2026-12-08 完成 |
| D2 | 会话键来源 | A 依次取 X-Taiyi-Session-Id、X-App-Sticky、user；B 只认 X-Taiyi-Session-Id | 已拍板（2026-12-07）：B |

已确定的事项（不再作为决策点）：缓存断点注入由每个节点上的“启用 Anthropic 缓存”开关控制，默认关闭。
