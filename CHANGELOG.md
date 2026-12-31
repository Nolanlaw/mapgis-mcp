# Changelog

## 3.1.0 (2026-12-31)

**中文**

- 项目改名为 `mapgis-mcp`，旧链接会自动跳转。
- 一条命令就能安装，不用下载源码或修改配置路径。运行 `mapgis-mcp` 会直接给出接入 Claude、Codex 等软件的命令。
- 自动查找电脑上的 MapGIS 6.7 和 Ghostscript。想让 AI 操作 MapGIS，运行一次 `mapgis-mcp --native` 就行。
- 搜索能听懂更多说法，例如压盖、拓扑检查、合并图层、花纹。
- CGCS2000 图件的预览图按米标注比例尺。
- 参数填错时会说明是哪一项、该怎么改。
- 内部代码按功能拆分成小模块，补充了测试。
- 重写中英文说明，配上效果图和常见问题。

**English**

- The project is now called `mapgis-mcp`. Old links redirect.
- Installs with one command, without a source checkout or edited paths. Running `mapgis-mcp` prints how to connect Claude, Codex and other apps.
- Finds MapGIS 6.7 and Ghostscript on your computer. Run `mapgis-mcp --native` once to let the AI use MapGIS itself.
- The search understands more everyday words for overlaps, topology checks, merging layers and patterns.
- Previews of CGCS2000 maps show the scale bar in metres.
- Errors name the argument that is wrong and how to correct it.
- The code is split into smaller modules, with more tests.
- New READMEs in Chinese and English with pictures and troubleshooting.
