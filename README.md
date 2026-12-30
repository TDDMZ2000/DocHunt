# DocHunt — 本地文档全文搜索

**DocHunt** 是一款免费、离线、轻量的 Windows 本地文档全文搜索引擎：输入关键词，直接搜到文档**正文内容**里的文字，而不只是文件名。所有数据只保存在本机，不联网、不上传。

![主界面](docs/screenshots/01_main.png)

<details>
<summary>更多截图（表格视图 / 正文预览）</summary>

![表格视图](docs/screenshots/02_table.png)

![正文预览](docs/screenshots/03_preview.png)

</details>

## 功能特性

- **全文检索**：支持 PDF、Word（.docx）、Excel（.xlsx）、PPT（.pptx）、EPUB、纯文本 / 代码等 50+ 种格式；基于 SQLite FTS5（trigram 分词），常规关键词约 0.1 秒出结果
- **中文 / 拼音 / 多词搜索**：`小猫`、`xiaomao`、`小狗 小猫`（空格分隔表示同时包含）都可以
- **命中高亮与预览**：结果卡片显示命中片段并高亮关键词；点开预览自动定位到命中位置，多处命中可逐处跳转（`←` `→`）
- **彩色文件类型标识**：PDF 红、Word 蓝、Excel 绿、PPT 橙、电子书 紫、文本 灰，图标 + 类型标签一眼可辨
- **5 种结果展示方式**：单列 / 双列 / 三列卡片、表格（可点表头排序）、磁贴，随时切换并记住
- **按需筛选**：文件类型、路径筛选（可粘贴文件夹或文件路径，也可只填文件夹名）、排序方式（相关度 / 修改时间 / 文件名）、每页条数
- **界面美观**：浅色 / 深色 / 跟随系统主题，6 种主题色，4 档字号；内置思源黑体（离线加载）
- **桌面体验**：无边框自绘窗口、系统托盘、开机自启（可选）、关闭按钮行为可设置、单实例保护
- **完全离线**：本地 HTTP 服务只监听 `127.0.0.1`，不收集任何数据

## 下载与安装（免安装版）

1. 打开本仓库的 [Releases](../../releases) 页面，下载最新版的 `DocHunt_vX.X.X_win64.zip`；
2. 解压到任意文件夹（例如 `D:\DocHunt`），双击 **`DocHunt.exe`** 即可运行（首次启动稍慢，之后几秒内出现窗口）；
3. 第一次使用：点左下角「管理文件夹」→ 添加要搜索的文件夹 → 点「增量索引」，等进度条走完即可开始搜索。

**系统要求**

- Windows 10 / 11（64 位）
- Microsoft Edge WebView2 运行时（Windows 11 自带；Windows 10 多数已随 Edge 安装，如缺失可从微软官网免费安装）
- 不需要安装 Python

> 索引数据保存在 `DocHunt.exe` 同目录的 `index\` 文件夹；设置保存在同目录的 `settings.json`。整个文件夹可以拷到别的电脑继续用（重新索引即可）。

## 从源码运行

需要 Python 3.10+（推荐 3.12 ~ 3.14，64 位）。

```bash
git clone https://github.com/TDDMZ2000/DocHunt.git
cd DocHunt
pip install -r requirements.txt
python desktop.py          # 桌面窗口版
# 或 python app.py         # 浏览器版：http://127.0.0.1:8765
```

## 使用说明

详细的启动方式、搜索语法、索引维护、设置项、快捷键与常见问题见 **[使用说明.md](使用说明.md)**。

常用快捷键：`Ctrl+F` 聚焦搜索框 · `Ctrl+,` 打开设置 · `/` 聚焦搜索 · `Esc` 关闭弹窗 · `←` `→` 预览内切换命中处。

## 项目结构

| 文件 | 作用 |
|---|---|
| `desktop.py` | 桌面窗口入口（pywebview）：启动本地服务、弹出窗口、托盘与关闭行为 |
| `app.py` | 本地 HTTP 服务与 API 路由 |
| `indexer.py` | 文件解析与索引建立（增量索引） |
| `search.py` | 搜索算法（FTS5 + LIKE 兜底、拼音、多词、片段高亮） |
| `fast_index.py` | 命令行多进程索引器（整盘 / 大规模索引用） |
| `rebuild_pinyin.py` | 命令行拼音索引重建器 |
| `tray.py` / `autostart.py` | 系统托盘 / 开机自启动 |
| `config.py` | 配置项（端口、支持的格式、路径等） |
| `dochunt.ico` | 应用图标 |
| `web/index.html` | 界面与交互（单文件 HTML/CSS/JS） |
| `web/fonts/` | 内置字体：思源黑体 Noto Sans SC（SIL OFL 1.1 授权） |

技术栈：Python + SQLite FTS5 + pywebview（Windows WebView2 后端）+ 原生 HTML/CSS/JS 前端，无前端构建步骤。

## 常见问题

- **搜索不到某个词？** 确认文件夹已加入索引且索引已完成；扫描版 PDF（纯图片）无法直接检索文字，需要先 OCR。
- **启动没反应？** 检查 8765 端口是否被占用，或是否有另一个 DocHunt 正在运行（单实例保护会唤起已有窗口）。
- **支持哪些格式？** 见 [使用说明.md](使用说明.md) 第五节；图片 / 音视频不建立索引。
- **索引数据在哪？** 软件目录下的 `index\search.db`，删除后重新索引即可重建。

## 致谢与许可

- 本项目基于 [MIT License](LICENSE) 开源。
- 内置字体 [Noto Sans SC](https://fonts.google.com/noto/specimen/Noto+Sans+SC)（思源黑体）遵循 SIL Open Font License 1.1。
- PDF 解析使用 [PyMuPDF](https://pymupdf.readthedocs.io/)（AGPL-3.0），Word / Excel / PPT 解析分别使用 python-docx、openpyxl、python-pptx。
