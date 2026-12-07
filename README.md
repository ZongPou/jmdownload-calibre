<p align="center">
  <img src="calibre_plugin/images/icon.png" alt="JMdownload 图标" width="180">
</p>

<h1 align="center">jmdownload-calibre</h1>

Calibre GUI 插件：输入漫画 ID 或网页链接，选择章节，下载并打包为 CBZ，带元数据导入当前书库。

## 插件功能

- **下载导入**：输入 JM 漫画 ID 或网页链接，自动下载、打包 CBZ 并导入 Calibre。
- **自动元数据**：写入标题、作者、标签、简介、日期和封面，无需手动编辑。
- **章节选择**：默认不超过 3 集时预选全部章节，更多章节可通过队列中的 **编辑** 选择。
- **下载队列**：下载中可继续追加漫画。等待中的任务可以调整章节，已完成或因判重跳过的任务也可以重新选集并继续下载。
- **封面预览**：章节读取与封面加载分开进行，纵向封面加载成功后补到队列。
- **下载进度**：按实际保存的图片更新。所选章节总页数未知时显示当前章节的页数进度，总页数确定后显示整项下载的百分比。
- **项目搭配**：结合 [calibre-metamanga](https://github.com/ZongPou/calibre-metamanga)，使用 AI 识别并更正元数据。
- **完整流程**：下载 → 打包 → 导入 → AI 校正，减少手动管理。

### 安装插件

- 使用本地 v0.3.12 构建包 `dist/jmdownload-calibre-v0.3.12.zip`。已发布的历史版本可从 [Releases 页面](https://github.com/ZongPou/jmdownload-calibre/releases) 获取。安装时直接选择 ZIP 文件。
- 打开 Calibre：**首选项 → 插件 → 从文件加载插件**，选择下载的 zip。
- 确认安装并重启 Calibre。
- 在系统 Python 中安装下载引擎：

   ```bash
   python -m pip install jmcomic
   ```

### 使用插件

- 点击 Calibre 工具栏中的 **JMdownload**。
- 输入一个或多个漫画 ID/网页链接，每行一个。
- 点击输入框下方的 **添加** 读取章节。解析结束后，点击队列行内的 **编辑** 可调整章节。
- 在章节窗口勾选章节或输入范围后保存。勾选队列中要下载的漫画，再点击 **下载勾选内容**。
- 下载过程中输入框保持可用，可以继续追加 ID。
- 下载窗口可最小化，后台任务继续运行，同时可操作 Calibre 主界面。再次点击工具栏 **JMdownload** 可恢复同一窗口和队列；章节选择只影响下载窗口。
- **关闭** 下载窗口会结束队列；后台工作需要保持 Calibre 运行。退出 Calibre 时会先结束后台任务。任务导入添加时所在的书库。
- 下载完成后，可以在同一队列行点击 **编辑**，选择下一批章节并保存。任务会重新勾选并回到等待状态，再点击 **下载勾选内容** 即可继续。点击行末的 **×** 可移除任务。
- 下载后的 CBZ 会带着标题、作者、标签、简介、日期和封面导入添加任务时所在的书库。
- 在工具栏 **JMdownload 右侧下拉菜单 → 配置…** 调整预选全部章节的集数门槛。默认门槛为 3 集，设为 `0` 时每次手动选集。

插件还支持：

- `jmcomic:<id>` 识别原漫画，选集使用附加的 `jmchapters:` 标识符区分；同一选集已入库时跳过，已有全本时跳过选集
- 每个下载任务默认按所选章节顺序每 20 集打包并入库为一本 CBZ，可在配置中修改「每卷集数」或选择「不分卷」
- `url:` 标识符，支持从书籍元数据回到漫画页面
- 代理、临时目录、解释器和网站域名配置
- 会话日志复制与环境诊断

## 界面截图

下载窗口显示任务的封面、已选章节范围和实际下载页数。截图中的进度条显示第 97 集已保存 17/26 页。

![JMdownload 下载窗口与章节页数进度条](docs/screenshots/jmdownload-window-v0.3.12.png)

章节选择示意（v0.3.4）。当前版本同样支持逐集勾选、全选、清空，以及输入 `1-10` 等范围批量选择。

![JMdownload 章节选择窗口](docs/screenshots/jmdownload-chapters-v0.3.4.png)


## 环境要求

- Calibre：插件声明最低版本为 7.0.0，本机使用 9.15.0 验证。
- 独立的系统 Python 与 `jmcomic` 下载引擎：本机使用 Python 3.13.13、jmcomic 2.7.8；可在插件配置中指定解释器路径。
- 能访问漫画接口及图片服务器的网络；需要时在插件配置中填写代理。

插件使用系统 Python 子进程下载，不向 Calibre 内嵌 Python 安装下载依赖。GUI 插件输出 CBZ，不需要 `calibredb` 在 PATH 中，也不需要 PDF 转换依赖 `img2pdf`。

## 许可证

本项目基于 [MIT License](LICENSE) 发布。

Copyright (c) 2026 yifenliwu

## 致谢

- [jmcomic-calibre](https://github.com/yifenliwu/jmcomic-calibre) —— 本项目的上游。本插件由其 `jmcal` CLI 改造而来，图片自然排序打包与 OPF 元数据生成逻辑源自上游实现。
- [jmcomic](https://pypi.org/project/jmcomic/) —— 提供漫画下载引擎。
- [Calibre](https://calibre-ebook.com/) —— 本插件基于其插件接口开发。

上述第三方软件遵循其各自的原许可证，本项目不包含、不重新分发其代码。
