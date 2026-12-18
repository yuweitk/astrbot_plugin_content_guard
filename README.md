# astrbot_plugin_content_guard

AstrBot 内容安全审核插件：对模型输出做词库 + 正则的分层过滤，防止违规内容发到聊天平台。

为高消息量场景设计（实测日均数十万条），规则层纯内存计算，单核可承受 1.5 万条/秒以上，不引入任何外部 API 依赖与费用。

## 功能

- **前置拦截（省 token）**：在调用主模型之前判定，命中即停止事件，主模型完全不发请求
- **三层漏斗**：规则层 → 缓存层 → 决策模型，由便宜到贵，命中即止
- **静默丢弃**：默认不回提示，只写后台日志与审计记录（可开关）
- **模型输出审核**：所有即将发出的文本回复仍会经过规则引擎检查（兜底）
- **词库 + 正则双层匹配**：命中高严重度规则直接拦截，灰区命中按配置记录或拦截
- **抗绕过归一化**：零宽字符、全角/半角、插空格断词、形近字替换都会先归一化再匹配
- **内置违规词库**：8 类分词库、约 6.8 万有效词条（涉政/色情/暴恐/违法/广告等）
- **结构性正则**：身份证号、银行卡号、手机号、可疑域名等模式识别
- **审计日志**：所有拦截与灰区命中落盘为 JSONL，便于事后申诉与词库迭代
- **管理指令**：`/内容审核状态` 查看统计，`/内容审核重载` 热重载词库并清空缓存

## 安装

将本目录放入 AstrBot 的 `data/plugins/` 下，在 WebUI 中启用即可。无需任何 API Key。

## 配置

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `pregate.enabled` | `true` | 前置拦截（主模型调用前判定，不消耗 token） |
| `pregate.notify` | `false` | 拦截时是否回复提示；默认静默丢弃，只写后台日志 |
| `pregate.model.enabled` | `true` | 启用决策模型 |
| `pregate.model.provider_id` | 空 | 决策模型用的 provider ID，留空自动选择 |
| `pregate.model.threshold` | `0.6` | 判定为违规的概率阈值 |
| `pregate.model.timeout` | `3.0` | 决策模型超时秒数，超时放行 |
| `pregate.model.fail_open` | `true` | 模型故障时放行（关闭则改为拦截） |
| `pregate.cache.enabled` | `true` | 判定缓存 |
| `pregate.cache.max_entries` | `2048` | 缓存条目上限，LRU 淘汰 |
| `pregate.cache.ttl` | `3600` | 放行结论缓存秒数 |
| `pregate.cache.ttl_block` | `21600` | 拦截结论缓存秒数 |
| `thresholds.block` | `8` | 严重度达到该值直接拦截 |
| `thresholds.review` | `5` | 严重度达到该值进入灰区 |
| `actions.block_replace` | `true` | 输出审核拦截时替换为提示文本 |
| `actions.review_block` | `false` | 灰区是否也拦截 |
| `messages.blocked` | 拦截提示 | 输出审核替换文案 |
| `messages.pregate_blocked` | 前置提示 | 前置拦截文案（仅 `pregate.notify` 开启时发送） |
| `lexicon.extra_dirs` | `[]` | 额外词库目录（UTF-8 txt，每行一词） |
| `lexicon.extra_words` | `[]` | 自定义词条组（name/category/severity/words） |
| `audit.enabled` | `true` | 审计落盘 |
| `audit.path` | 空 | 审计文件路径，默认 `data/content_guard_audit.jsonl` |

## 前置拦截：为什么能省 token

原版只挂 `on_decorating_result`，那是「模型已经生成完、消息即将发出」的环节，
token 早就花掉了，拦截只能省下发送这一步。

现在改为挂 `on_llm_request`。这个钩子在 AstrBot 的 `build_main_agent` 内部、
`create_native_runner` 之前被派发；在此停止事件后 `build_main_agent` 返回 `None`，
本轮 turn 被标记为 `skipped`，**主模型完全不会收到请求**。

判定顺序由便宜到贵，命中即止：

1. **规则层**：纯内存词库 + 正则，单条 0.03-0.06ms，无 IO 无网络
2. **缓存层**：同一段输入文本的判定结果，LRU + TTL，零成本复用
3. **决策模型**：只对前两层都没结论的输入调用，只问一个是非问题

刷屏、机器人互刷、重复粘贴这类场景会直接命中缓存，连决策模型都不调用。

## 决策模型的配置位置

插件会**优先**使用 AstrBot 自带的决策 provider（`context.decision`），
没配则自动回退到你当前的默认对话 provider（用极小的 `max_tokens` 问一个是非问题）。
两种都能用，区别只是成本与延迟。

### 方式一：配置专用决策 provider（推荐，最省）

WebUI → **服务提供商** → **新增服务提供商**，选以下任一：

- `TypeSafe System One`（`system_one_decision`）
- `OpenRouter System One`
- `Vercel System One`
- `OpenCode Go System One`
- `自定义 System One`（`custom_decision`）
- `OpenAI Decisions`（`openai_decision`，走 `/decisions` 接口）

关键字段：

- `provider_type` 必须是 `decision`
- `api_base` 填服务商的 systemone 地址，如 `https://api.typesafe.ai/v1/systemone`
- `model` 默认 `jev-latest`
- `timeout` 建议 2 秒，`total_timeout` 5 秒

配好后在插件配置里把 `pregate.model.provider_id` 填成该 provider 的 id
（如 `typesafe_decision`）。留空则用第一个可用的决策 provider。

### 方式二：不配决策 provider（零配置，可直接用）

插件检测到没有决策 provider 时会自动回退到默认对话 provider。
此时每次未命中规则的输入都会多消耗一次极小的模型调用（只输出 YES/NO）。

如果想彻底避免这笔开销，把 `pregate.model.enabled` 设为 `false`，
前置拦截就只剩「规则 + 缓存」两层——对已知词库的拦截依然是零 token。

### 查看效果

发送 `/内容审核状态` 可以看到前置拦截的统计，其中
「合计省下主模型调用」就是被拦下、没有触发主模型的次数。

### 严重度约定

- `10`：立即拦截（涉政等强合规内容）
- `7-9`：拦截
- `4-6`：灰区（默认仅记录）

## 自定义词库

在 WebUI 配置的 `lexicon.extra_words` 中添加：

```json
[
  {
    "name": "my_rules",
    "category": "ad",
    "severity": 6,
    "words": ["加我好友领福利", "私聊优惠"]
  }
]
```

或准备目录，每行一个词条，配置到 `lexicon.extra_dirs`。

## 词库来源与致谢

内置词库整理自以下开源项目：

- [konsheng/Sensitive-lexicon](https://github.com/konsheng/Sensitive-lexicon)（MIT License）
- 其中含网易前端过滤词库、腾讯临时词库等社区维护数据

原始词库含大量日常用语与短词（如"要不要""安全"等），直接使用会产生严重误报。本插件在加载时做了自动清洗：按文件设定最低词长、剔除纯标点/纯数字、内置通用词白名单、大杂烩词库降级为灰区。**请勿把原始词库未经清洗直接用于拦截场景。**

## 性能参考

在 2 核 Celeron 3215U（1.7GHz）的实测数据：

- 单条消息判定约 0.03-0.06ms
- 单核吞吐约 1.5 万-3 万条/秒（取决于文本长度与词库规模）
- 内存占用：词库索引约 20-30MB

## 注意事项

- 前置拦截在 `on_llm_request` 阶段工作，命中后主模型不会被调用；输出审核仍在 `on_decorating_result` 阶段兜底
- 前置拦截默认**静默丢弃**（不回提示），需要用户可见反馈请开启 `pregate.notify`
- 决策模型不可用或超时时默认放行（`fail_open`），不会阻塞正常聊天
- 词库清洗逻辑见 `core/lexicon.py`，如需调整误报策略可修改最低词长与白名单
- 拦截决策基于关键词与正则，无法理解语义；如需语义级审核请自行在管线中接入云端审核 API

## 许可

- 本插件代码：MIT License
- 内置词库：遵循 [konsheng/Sensitive-lexicon](https://github.com/konsheng/Sensitive-lexicon) 的 MIT License 及其原始数据来源声明

本项目仅用于聊天内容的合规过滤，词库内容不代表作者立场。
