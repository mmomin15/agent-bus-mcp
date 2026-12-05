# agent-bus 命令速查

## 身份与角色
| 命令 | 作用 |
|---|---|
| `agent-bus whoami` | 当前对话的有效身份（含 icon、source） |
| `agent-bus role list` | 已注册角色（图标/类型/说明） |
| `agent-bus role add <id> --icon <emoji> [--name ..] [--description ..]` | 注册新角色（图标必填） |
| `agent-bus role update <id> [--icon ..]` | 修改图标/名称/说明 |
| `agent-bus role remove <id>` | 删除自定义角色 |
| `agent-bus identity claim <role> [--session-id ..]` | 确认本对话的身份 |
| `agent-bus identity claims` | 查看所有对话的认领情况 |
| `agent-bus identity use <role> --workspace <path>` | 把项目的“建议角色”设为该角色（不自动生效） |
| `agent-bus identity icons` | 预设图标 |

`source` 取值：`env`（环境变量）、`claimed`（用户已确认）、`unclaimed`（待确认）、
`unregistered`（引用了未注册的角色）。

## 以当前对话身份调用（推荐，agent 用这个）
| 命令 | 作用 |
|---|---|
| `agent-bus call --list` | 列出所有工具与参数 |
| `agent-bus call bus_whoami` | 我是谁、能否收发 |
| `agent-bus call bus_set_identity agent_id=reviewer` | 确认本对话的角色 |
| `agent-bus call bus_send to=reviewer content="..." [topic=..]` | 发送，回执含 `delivery.pushed` |
| `agent-bus call bus_inbox agent_name=reviewer` | 收件箱 |
| `agent-bus call bus_wait_message agent_name=reviewer timeout=30` | 阻塞等待 |
| `agent-bus call bus_ack agent_name=reviewer message_ids='["id"]'` | 确认 |

以下是不带身份门禁的底层管理命令（脚本/人用）：

## 消息
| 命令 | 作用 |
|---|---|
| `agent-bus send --from A --to B --topic T "内容"` | 发送 |
| `agent-bus inbox --agent B [--all] [--no-mark-read]` | 收件箱 |
| `agent-bus ack --agent B <id>...` | 确认 |
| `agent-bus listen --agent B --timeout 300` | 阻塞等待 |
| `agent-bus history A B` | 两方对话记录 |
| `agent-bus agents` | 在线情况与当前会话 |

## 接入
| 命令 | 作用 |
|---|---|
| `agent-bus hooks show --harness claude\|antigravity` | 打印 hook 配置 |
| `agent-bus hooks install --harness claude\|antigravity` | 合并写入（自动备份） |
| `agent-bus platform` / `agent-bus stats` | 平台能力 / 统计 |
| `agent-bus identity unclaim <session…>` | 删除某些会话的认领（认领不会自动删除，关闭的对话恢复后仍保留角色；这里用于手动清理） |

## MCP 工具
`bus_whoami` `bus_list_roles` `bus_set_identity` `bus_send` `bus_inbox`
`bus_wait_message` `bus_ack` `bus_history` `bus_list_agents` `bus_register`
`bus_heartbeat` `bus_stats`

## 环境变量
| 变量 | 作用 |
|---|---|
| `AGENT_BUS_AGENT_ID` | 为该终端显式指定角色（仍须是已注册角色） |
| `AGENT_BUS_IDENTITY_POLICY` | `required`（默认，未确认禁止通信）/ `optional`（仅测试） |
| `AGENT_BUS_TRUST_POLICY` | `verified_only` 拒绝未认证发送方 |
| `AGENT_BUS_MAX_CONTENT_BYTES` | 单条消息上限，默认 64KiB |
| `AGENT_BUS_BASE_STATUSLINE` | 状态栏包装器要串联的原状态栏 |
