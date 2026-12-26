# 数据中台管理 MCPHub

在数据中台主机使用 [hub.py](../scripts/hub.py)。下文从本 Skill 根目录运行，换工作目录时用绝对路径。管理配置默认读 `~/.config/strathive-tools/admin.json`，替换时在子命令前用 `--config FILE`。只允许管理账号读写该文件，权限设为 0600。

- `base_url` 是 MCPHub 本机回环根地址，不带 `/api`。后台的 `username`、`password` 用于配置服务和分组。用户浏览器访问 `console_url` 指定的管理站点根地址。
- `operator_username`、`operator_password` 对应上游授权和消费代理使用的操作账号。用户在该账号下绑定一次。独立客户端无需登录管理站点。业务组 `group` 默认为 `strathive`，工具名前缀分隔符 `name_separator` 默认为 `-`。管理凭据不进入仓库、队列、飞书或命令行。
- 先执行 `python3 -IB scripts/hub.py inventory` 记录本次涉及的组成员、工具清单及 Skill 版本。写入超时或回读不符时先重新盘点。变更期间避免同时在后台编辑该组。管理接口状态与消费端可见性要分别验证。

## 搜索与接入 MCP

`python3 -IB scripts/hub.py search "关键词"` 通过 MCPHub 查 Registry、内置市场及 skills.sh。可用 `--source registry|market|skills` 单查。查看 `errors` 区分上游异常和无匹配。配合[跨来源调研](workflow.md)核实发布方、版本、实际运行命令、依赖和权限。不要执行市场返回的安装命令。

按核对结果写一份无密钥 JSON。仅按需选用一种授权方式。公开服务省略 `oauth` 和 `credentialTemplate`。个人 OAuth 添加 `"oauth":{"identityMode":"personal"}`。个人访问令牌可按服务要求绑定请求头，例如下方配置。API Key 若要求独立请求头则改为相应名称并去掉 `prefix`。

```json
{
  "name": "filings",
  "type": "streamable-http",
  "url": "https://provider.example/mcp",
  "credentialTemplate": [{"target": "headers", "name": "Authorization", "prefix": "Bearer "}]
}
```

```sh
python3 -IB scripts/hub.py add-server /path/to/filings.json
python3 -IB scripts/hub.py auth-start filings
python3 -IB scripts/hub.py auth-status filings
python3 -IB scripts/hub.py inspect-server filings
python3 -IB scripts/hub.py publish-server filings search_filings
```

1. 也支持 `sse`。可信 stdio 以 `type=stdio`、`command`、`args` 替代远程地址，密钥用 `credentialTemplate` 绑定 `env`。核实包版本、执行权限和容器内路径后显式加 `--allow-stdio`。创建即可能运行，先核查再创建。同名服务不会被覆盖。
2. 公开服务跳过授权步骤。需要用户配合时，`auth-start` 返回管理页面地址和绑定状态。按[授权流程](workflow.md)经飞书请用户用操作账号打开页面，选择对应服务完成授权或录入凭证。OAuth 要在同一浏览器发起并完成，MCPHub 使用浏览器 Cookie 校验。不要转发 OAuth 跳转链接、验证码、密钥或浏览器会话。用户回复后用 `auth-status` 复核。`bound=true` 仅说明已绑定。
3. `inspect-server` 以操作账号检查连接、工具短名和入参。先核对工具实际语义和副作用。确认连接后只发布需要的工具。新成员默认不发布提示词、资源或未来新增的工具。已在组内的服务默认追加工具，使用 `--replace` 前核对全部现有使用方和要保留的工具。
4. 用[消费端脚本](tools.md)重新列目录并按返回的完整工具名调用公开样本。新增服务验收失败时用 `unpublish-server NAME` 撤出本组，已有服务按记录的原短名清单 `publish-server NAME TOOL ... --replace` 恢复。原来全选或含固定工具、别名等特殊配置的，按变更前记录在后台复核恢复。撤出组不会停止上游进程或吊销授权。

## 接入 Skill 与回退

```sh
python3 -IB scripts/hub.py import-skill /path/to/reviewed-skill.zip
python3 -IB scripts/hub.py publish-skill reviewed-skill
python3 -IB scripts/hub.py revisions reviewed-skill
```

- 导入可选含 `SKILL.md` 的本地目录、ZIP、`https://github.com/OWNER/REPO/tree/COMMIT/DIR` 或 `https://skills.sh/OWNER/REPO/SKILL`。优先固定到已审查的提交。腾讯 SkillHub 等国内市场的技能包先核对发布者、版本、文件摘要和脚本，按本地目录或 ZIP 导入，保留来源及摘要，避免直接在主机执行市场安装器。
- 本地包限 512 文件、16 MiB，拒绝隐藏文件、链接和越界路径。根目录 `SKILL.md` 的 YAML 须有规范的小写短横线名称和非空描述。ZIP 支持根目录文件或单层包装目录。导入后需单独发布。消费端复查实际目录、正文和关键附件，禁止把读取成功当成客户端已安装。
- 同名更新先记录 `inventory` 的版本和 `revisions` 的修订号。优先另取版本化名称并行验证。确需原名更新时先确认可中断，再 `unpublish-skill NAME`，用 `import-skill PATH --expected-version HASH` 导入并重新发布。其他组仍使用或全局发布时禁止原名替换。回退时先撤销当前发布，`restore-skill NAME REVISION` 后核对版本，再恢复发布和消费端验证。
