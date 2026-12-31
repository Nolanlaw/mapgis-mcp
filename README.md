# MapGIS MCP

**让 AI 看懂、检查和修改 MapGIS 图件**

[English](README.en.md) · **中文**

![AI 在 1:5 万地质图上找到一处地层压盖并标出位置](docs/images/overview.zh.png)

[![安装测试](https://github.com/Nolanlaw/mapgis-mcp/actions/workflows/install.yml/badge.svg)](https://github.com/Nolanlaw/mapgis-mcp/actions/workflows/install.yml) [![许可证](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE) ![Windows 10 | 11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4)

直接读写 MapGIS 6.7 的点、线、区文件（`.WT`、`.WL`、`.WP`）：查压盖、核对坐标系、检查图例编码、改属性和样式，还能转给 ArcGIS Pro、CorelDRAW、Surpac 使用。**大部分功能不需要安装 MapGIS。**

## 可以这样说

- “检查 `D:\图件\地质图.WP` 有没有压盖和缝隙，把位置标在图上给我看。”
- “这几个文件的坐标系一致吗？是 CGCS2000 的几度带，中央经线多少？”
- “把地层代号 J2x 的面改成和图例一致的颜色，另存一份。”
- “用这个 `钻孔.csv` 画勘探线剖面图和柱状图。”
- “比较修改前后的两幅图，列出改了哪些地方。”
- “把这三个文件导出成 ArcGIS Pro 能打开的数据。”

<a id="install"></a>

## 安装

需要 Windows 10 或 11（64 位）。MapGIS 6.7 可选，用到原生功能时才需要。

**省事的办法：让 AI 替你装。** 把下面这句话发给 Claude Code、Codex 这类能运行命令的 AI：

```text
帮我装好 mapgis-mcp，并接到你自己身上。安装说明：
https://github.com/Nolanlaw/mapgis-mcp#install
```

**自己动手也只要几步。** 按 `Win` 键，输入 `cmd`，回车，打开命令提示符。

**1.** 安装 [uv](https://docs.astral.sh/uv/)，它会自动准备好 Python。装完关掉窗口，重新打开一个。

```bat
winget install astral-sh.uv
```

**2.** 安装 mapgis-mcp。装完同样重新打开一个窗口。

```bat
uv tool install --python 3.12 https://github.com/Nolanlaw/mapgis-mcp/archive/refs/heads/main.zip
uv tool update-shell
```

**3.** 运行一次。看到“安装成功”就装好了，窗口里还会列出接入 AI 软件的命令。

```bat
mapgis-mcp
```

电脑上装有 MapGIS 6.7，想让 AI 直接操作它，就运行：

```bat
mapgis-mcp --native
```

只需运行一次，它会记住，AI 软件的配置不用改。找不到 MapGIS 时，它会告诉你怎么指定文件夹。`mapgis-mcp --no-native` 可以关掉。

**4.** 接到你的 AI 软件上：

| AI 软件 | 怎么接 |
| --- | --- |
| Claude Code | 运行打印出来的 `claude mcp add …` 那一行 |
| Codex | 运行打印出来的 `codex mcp add …` 那一行 |
| Claude 桌面版 | 设置 → 开发者 → 编辑配置，贴入打印出来的 JSON，保存后从托盘彻底退出再打开 |
| Cursor | 把 JSON 贴进 `%USERPROFILE%\.cursor\mcp.json` |
| VS Code | `Ctrl+Shift+P` → **MCP: Add Server** → **Command (stdio)**，填刚才打印的 `.exe` 完整路径 |

配置文件里已经有别的服务时，只把里面那一段加进 `mcpServers`。JSON 长这样：

```json
{
  "mcpServers": {
    "mapgis": {
      "command": "C:\\Users\\你的用户名\\.local\\bin\\mapgis-mcp.exe"
    }
  }
}
```

开一个新对话，先问一句：**“检查一下 MapGIS 工具的运行环境”** 能答上来就可以用了。

<details>
<summary>给代为安装的 AI 看</summary>

不在交互窗口中运行 `mapgis-mcp` 时，它会作为 MCP 服务启动，不打印说明，所以请直接用下面的命令接入。把路径换成 `uv tool dir --bin` 显示的文件夹，要写完整路径。

```bat
claude mcp add --scope user mapgis -- "C:\Users\你的用户名\.local\bin\mapgis-mcp.exe"
codex mcp add mapgis -- "C:\Users\你的用户名\.local\bin\mapgis-mcp.exe"
```

上面提到的 `--native` 也可以直接加在这两行命令的末尾。

winget 首次运行会询问是否同意条款，可以加上 `--accept-source-agreements --accept-package-agreements`。`mapgis-mcp --version` 可以确认安装。

</details>

## 它能做什么

| 方面 | 内容 |
| --- | --- |
| **读写图件** | 点、线、区的图形、属性和样式，修改先做在副本上，核对通过再写出 |
| **检查** | 压盖、缝隙、悬挂线、坐标系、图例和编码（GB/T 958-2015、DZ/T 0179-2025）、注记互压 |
| **制图** | 从 GeoJSON 和 CSV 生成图件，钻孔剖面与柱状图，注记避让，图幅接边 |
| **比对** | 修改前后逐条记录、逐像素对比，输出对比图 |
| **交换** | ArcGIS Pro（`.gpkg`）、Surpac（`.str`）、CorelDRAW（DXF、SVG）、QGIS、GeoSciML |
| **配合 MapGIS 6.7** | 生成工程文件 `.MPJ`，用 MapGIS 自己的出图功能导出 PDF 和 TIFF |

## 用之前先了解

- 原始文件不会被覆盖，结果总是写到新文件，默认放在 `%LOCALAPPDATA%\mapgis-mcp\deliverables`，用 `--root` 可以换文件夹。
- 只看文件本身无法确定坐标系时，它会说“未知”，不会替你猜。
- 导出 PDF、TIFF、JPEG 图片需要另装免费的 64 位 [Ghostscript](https://ghostscript.com/releases/gsdnld.html)。
- 在 MapGIS 6.7 上测试过，其他版本没有测试。
- AI 读到的文字、数据和预览图会作为对话内容发给你使用的 AI 服务商。工具本身只在你的电脑上运行，不会另外上传文件。涉密资料请先确认能不能这样用。

## 遇到问题

<details>
<summary>提示“‘mapgis-mcp’ 不是内部或外部命令”</summary>

关掉命令提示符，重新打开一个再试。还不行就运行 `uv tool update-shell`，再重新打开一次，或者重启电脑。

</details>

<details>
<summary>下载很慢，或者中途断开（国内网络）</summary>

先在同一个窗口里运行这两行，换成国内镜像，再重新执行第 2 步：

```bat
set UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
set UV_PYTHON_INSTALL_MIRROR=https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone
```

GitHub 本身打不开时，用浏览器下载 [ZIP 文件](https://github.com/Nolanlaw/mapgis-mcp/archive/refs/heads/main.zip)，再从本地安装：

```bat
uv tool install --python 3.12 "%USERPROFILE%\Downloads\mapgis-mcp-main.zip"
```

</details>

<details>
<summary>Windows 的“智能应用控制”拦截了程序</summary>

换用 Python 自带的方式安装和启动：

```bat
winget install Python.Python.3.12
```

重新打开一个窗口，再运行：

```bat
py -3.12 -m pip install https://github.com/Nolanlaw/mapgis-mcp/archive/refs/heads/main.zip
py -3.12 -m mapgis_agent
```

最后一行会打印接入 AI 软件的命令，照着用就行。

</details>

<details>
<summary>AI 说找不到这个工具</summary>

改完配置要重启 AI 软件，再开一个新对话。在 Claude Code 里输入 `/mcp` 可以看到连接状态。

</details>

没解决？[提一个 issue](https://github.com/Nolanlaw/mapgis-mcp/issues)，附上报错内容和 `mapgis-mcp --version` 的结果。

## 更新和卸载

```bat
uv tool upgrade mapgis-mcp
uv tool uninstall mapgis-mcp
```

第一行更新，第二行卸载。运行前先退出 AI 软件，否则会提示文件正在使用。

卸载时也把 AI 软件里的那段配置删掉，例如 `claude mcp remove --scope user mapgis`。设置和记录在 `%LOCALAPPDATA%\mapgis-mcp`，不需要了可以一起删。

## 更多

工作方式：AI 软件通过 [MCP](https://modelcontextprotocol.io) 调用本工具，文件由本机的 Python 程序直接解析，原生功能再调用你电脑上的 MapGIS。

文档：[功能清单](docs/CAPABILITIES.md) · [配合 MapGIS 使用](docs/NATIVE.md) · [数据库](docs/DATABASES.md) · [验证记录](docs/VALIDATION.md) · [资料来源](docs/SOURCES.md) · [更新记录](CHANGELOG.md)

以 [Apache 2.0](LICENSE) 许可证发布。本项目与 中地数码（MapGIS） 没有关系，也未获得其认可，软件名称归各自所有者。
