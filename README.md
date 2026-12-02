# whucs-cgtools

武汉大学计算机学院希冀平台（<https://cslabcg.whu.edu.cn/>）本地开发工具。

`whucs` 把平台上的课程实验映射到本地目录：自动登录、发现课程/作业/实验容器、
在本地与容器之间做**显式三方同步**（`status` / `pull` / `push`），并下载课程数据包。

## 快速开始

```bash
git clone https://github.com/GuGuMur/whucs-cgtools.git
cd whucs-cgtools
uv sync 
uv run --locked python -m src --help
```

打开 `config.json`，将 `username` 和 `password` 的示例值换成自己的学号和密码。

登录时，打开终端提示的验证码图片，再回到终端输入验证码。

```bash
uv run --locked whucs --ocr manual login
```

### 3. 查找并拉取实验

先列出课程，再根据每一步的输出替换下一条命令里的示例 ID。`pull` 会把实验文件同步到 `labs/`。

```bash
uv run --locked whucs courses
uv run --locked whucs assignments --course 21
uv run --locked whucs guides --assign 902
uv run --locked whucs pull 2211
```

## 配置

默认依次查找 `./config.json`、`~/.config/whucs-cgtools/config.json`，也可用
`--config` 或 `$WHUCS_CONFIG` 指定。已有配置时直接编辑原文件。

可选字段：

| 字段 | 默认 | 说明 |
|---|---|---|
| `base_url` | `https://cslabcg.whu.edu.cn` | 平台地址 |
| `workspace` | 当前目录 | 本地工作区根，实验目录在 `labs/` 下 |
| `state_dir` | `~/.local/state/whucs-cgtools` | Cookie、容器缓存 |
| `sync_exclude` | 默认忽略规则 | fnmatch 规则数组，默认值见 [配置源码](src/config.py) |
| `captcha_retries` | `3` | 验证码错误时的重试次数 |

建议 `chmod 600 config.json`；工具会检查并在权限过宽时警告，日志/异常不会输出密码。

可选依赖可以按需安装。

```bash
uv sync --locked --extra ocr   # 安装后用 whucs login 自动识别验证码
uv sync --locked --extra labs  # 本地运行 notebook
```

## 常用命令

```bash
# 启动实验容器（会打印 container / notebook / Jupyter URL）
uv run whucs env 2211

# 检查状态和上传预览（示例目录是 labs/902/2211-KNN-介绍）
uv run whucs status 2211
uv run whucs push 2211 --dry-run
uv run whucs push 2211

# 从仓库根目录进入已同步的实验，省略 guide 参数
(cd labs/902/2211-KNN-介绍 && uv run whucs --config ../../../config.json status)

# 课程数据包（下载到 materials/，并自动排除在同步之外）
uv run whucs materials 2211 --extract

# 在远端 kernel 执行代码 / 用远端 shell
uv run whucs run 2211 -c 'print("hello"); import sys; print(sys.version)'
uv run whucs run 2211 --file ./demo.py
uv run whucs run 2211 --notebook ./demo.ipynb      # 逐 code cell 执行
uv run whucs shell 2211 --cmd 'pwd; ls work'
uv run whucs shell 2211                            # 交互式，Ctrl-D / exit 退出
uv run whucs kernel list 2211

# 浏览器里使用远端 Jupyter（本地反向代理，含 WebSocket）
uv run whucs lab 2211 --browser
# 打开 http://127.0.0.1:<随机端口>/<container>/tree

# 在容器里执行 notebook（本地只编辑代码，不跑数据）
uv run whucs load-data 314 --refresh-env   # 把数据载入服务器
uv run whucs nb remote 314 "labs/902/314-验证02-基于KNN的手写字识别/kNN_hand_writing.ipynb"
# 只上传 notebook，避免把数据文件推来推去
uv run whucs push 2211 --include '*.ipynb'
```

常用选项：

- `--json`：机器可读输出（脚本/CI）
- `--force`：冲突时选择一侧覆盖（pull 用远端，push 用本地）
- `--refresh-env`：容器过期（502/503）时重新发现/启动
- `--workspace/-w`：指定工作区根目录
- `--include '*.ipynb'`：status/pull/push 只处理匹配的文件（可重复）

全局选项可以放在子命令前后（`whucs env 2211 --json` 等价于
`whucs --json env 2211`）。

## 同步语义

同步单位是 **guide（实验容器）**。远端范围是 notebook 所在目录：guide 2211 是
`work/`，guide 313 是容器根目录。本地状态记录在 `.whucs/manifest.json`：

```json
{
  "assign_id": 902,
  "guide_id": 2211,
  "title": "KNN-介绍",
  "remote_root": "work",
  "notebook": "work/kNN__.ipynb",
  "files": {
    "kNN__.ipynb": {"local_hash": "…", "remote_hash": "…", "size": 17013}
  }
}
```

每次同步对比三方（base=上次同步哈希、local=当前文件、remote=容器内容）：

| 情况 | status | pull | push |
|---|---|---|---|
| 两边都没变 | 已同步 | 跳过 | 跳过 |
| 仅本地新增 | 仅本地 | 跳过 | 上传 |
| 仅远端新增 | 仅远端 | 拉取 | 跳过 |
| 本地改了、远端没变 | 本地已改 | 跳过 | 上传 |
| 远端改了、本地没变 | 远端已改 | 拉取 | 跳过 |
| 两边改成一样 | 内容一致 | 更新基准 | 更新基准 |
| 两边都改且不同 | 双方都改 | **冲突** | **冲突** |
| 首次同步内容不同 | 首次冲突 | **冲突** | **冲突** |
| 本地删除 | 本地已删 | 跳过 | 删除远端 |
| 远端删除 | 远端已删 | 删除本地 | 跳过 |

冲突默认只报告、不写文件；`--force` 才覆盖，覆盖前会把本地文件备份到
`.whucs/backup/<时间戳>/`。`--dry-run` 只展示计划。

notebook 的哈希按规范化 JSON 计算（键顺序/缩进不影响），因此拉取后再次
`status` 不会出现假变更。二进制文件走 Jupyter 的 base64 格式往返。

## 远程执行

`run` 通过 Jupyter kernel WebSocket 执行代码：

- 默认新建 kernel，执行完删除；`--reuse` 复用容器里已有的 kernel，
  `--keep` 保留本次 kernel（`whucs kernel stop <guide> --all` 清理）。
- 默认把 kernel 的 cwd 切到 notebook 所在目录（2211 是 `~/work`，313 是 `~`），
  `--no-chdir` 可关闭。
- 流式输出 stdout/stderr，`execute_result` 直接打印；出错时打印 traceback 并退出码 1。
- `--timeout` 超时会调用 kernel interrupt；`--json` 输出结构化结果。
- 内核名默认读 notebook 的 `kernelspec`，也可 `--kernel-name` 指定。

`shell` 使用 Jupyter terminal（远端 PTY）：

- `--cmd` 一次性执行命令，输出经过唯一标记截取，退出码透传。
- 不带 `--cmd` 是交互式 shell；退出时让远端 shell 自己 `exit`。
- 平台 WAF 会拦截 `DELETE /api/terminals/<n>`（403 HTML），因此清理策略是
  “发 exit + 关闭 WebSocket”，并用 DELETE 做兜底。

`lab` 在 `127.0.0.1` 起反向代理：

- 路径保留 `/<container>/` 前缀，Jupyter 的 base_url 和相对路径不用改写；
- 每个上游请求注入平台 Cookie；`Set-Cookie` 去掉 Domain/Secure 供浏览器存储；
- 若上游没有下发 `_xsrf`，代理会补一个，保证前端 XSRF 正常；
- WebSocket 的 `Origin` 改写为平台地址，否则 Jupyter 拒绝跨域；
- 只监听回环地址，且拒绝 `/<container>/` 之外的路径。

## 服务器执行 notebook

`nb remote` 不在本地运行任何课程代码：

1. 读取本地 `.ipynb`，上传到容器的远端路径（`work/kNN__.ipynb` 或根目录）；
2. 通过 Jupyter terminal 在容器里执行
   `jupyter nbconvert --to notebook --execute --inplace --ExecutePreprocessor.timeout=...`；
3. 执行完成后通过 contents API 读取远端 notebook，取回本地（默认）；
4. `--no-fetch` 只执行不取回，`--no-push` 执行远端已有版本。

数据用 `whucs load-data <guide>` 载入（平台确认页的 POST 表单，不是下载到本地）；
命令会等待 `kNN_*.tgz` 出现在容器根目录。课程数据、图片、docx 都不进本地。

`nb run`（本地 nbclient）仍保留，仅用于离线调试；按课程要求不要用它跑实验数据。

