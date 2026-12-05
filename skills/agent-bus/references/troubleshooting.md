# 排错

## 新对话状态栏显示 `❓ 待确认`
正常。新对话不继承身份。`agent-bus identity claim <role>` 或让 agent 调用 `bus_set_identity`。

## 发消息返回 `identity_required`
看返回里的 `suggested_agent_id` 和 `available_roles`，问用户后 claim。

## 返回 `role_not_registered`
角色不在注册表里。`agent-bus role list` 看现有角色；需要新增请人类执行
`agent-bus role add <id> --icon <emoji>`。

## 对方收不到
1. `agent-bus agents` 看对方是否在线、`CURRENT SESSION` 是否有值。
2. 看回执 `delivery.method`：`uds` 是实时；`file` 只是落盘。
3. 对方对话必须装了 hook（`agent-bus hooks install --harness ...`）才会在
   每轮自动读到；否则要主动 `bus_inbox`。
4. 完全停止的进程无法被唤醒，消息会持久保存到下次启动。

## 两个对话用了同一个角色
认领时会收到 `warnings`。同名对话会抢同一个收件箱，让其中一个改用别的角色。

## 状态栏没变化
`statusLine` 只在 Claude Code 启动时读取，重启即可。

## 看日志
`tail ~/.agent-bus/hook.log`，`agent=` 就是 hook 解析出的身份，`source=` 是来源。

## 对方是空闲的 Antigravity，消息迟迟不读

`agy` 没有唤醒接口。在 **tmux** 里运行 `agy` 时，发送消息会往它的窗格输入一句
提示（`bus_send` 返回 `pushed: true, method: tmux`）；不在 tmux 里则只写收件箱，
等它下一轮才读到。发送方的 MCP 服务需要是新版本（重启对话后才会加载）。
