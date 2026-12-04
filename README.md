# astrbot_plugin_content_guard

AstrBot 内容安全审核插件：对模型输出做词库 + 正则的分层过滤，防止违规内容发到聊天平台。

为高消息量场景设计（实测日均数十万条），规则层纯内存计算，单核可承受 1.5 万条/秒以上，不引入任何外部 API 依赖与费用。

## 功能

- **模型输出审核**：所有即将发出的文本回复都会经过规则引擎检查
- **词库 + 正则双层匹配**：命中高严重度规则直接拦截，灰区命中按配置记录或拦截
- **抗绕过归一化**：零宽字符、全角/半角、插空格断词、形近字替换都会先归一化再匹配
- **内置违规词库**：8 类分词库、约 6.8 万有效词条（涉政/色情/暴恐/违法/广告等）
- **结构性正则**：身份证号、银行卡号、手机号、可疑域名等模式识别
- **审计日志**：所有拦截与灰区命中落盘为 JSONL，便于事后申诉与词库迭代
- **管理指令**：`/内容审核状态` 查看统计，`/内容审核重载` 热重载词库

## 安装

将本目录放入 AstrBot 的 `data/plugins/` 下，在 WebUI 中启用即可。无需任何 API Key。

## 配置

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `thresholds.block` | `8` | 严重度达到该值直接拦截 |
| `thresholds.review` | `5` | 严重度达到该值进入灰区 |
| `actions.block_replace` | `true` | 拦截时替换为提示文本（关闭则整条丢弃） |
| `actions.review_block` | `false` | 灰区是否也拦截 |
| `messages.blocked` | 拦截提示 | 替换后的文案 |
| `lexicon.extra_dirs` | `[]` | 额外词库目录（UTF-8 txt，每行一词） |
| `lexicon.extra_words` | `[]` | 自定义词条组（name/category/severity/words） |
| `audit.enabled` | `true` | 审计落盘 |
| `audit.path` | 空 | 审计文件路径，默认 `data/content_guard_audit.jsonl` |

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

- 本插件只审核**模型输出**，不拦截用户输入（输入侧请使用 AstrBot 内置的内容安全配置）
- 词库清洗逻辑见 `core/lexicon.py`，如需调整误报策略可修改最低词长与白名单
- 拦截决策基于关键词与正则，无法理解语义；如需语义级审核请自行在管线中接入云端审核 API

## 许可

- 本插件代码：MIT License
- 内置词库：遵循 [konsheng/Sensitive-lexicon](https://github.com/konsheng/Sensitive-lexicon) 的 MIT License 及其原始数据来源声明

本项目仅用于聊天内容的合规过滤，词库内容不代表作者立场。
