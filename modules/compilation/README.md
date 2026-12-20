# 合集功能：Mac 本地切换步骤（阶段4）

把 `feat/compilation` 应用到 Mac 本地 Y2A-Auto（4.12.0，`~/Downloads/Y2A-Auto`，容器 y2a-auto）。
规则以《儿歌视频搬运与合集规范》为准。以下步骤在 Mac 上执行，Agent 不能在 Mac 跑终端命令。

## 1. 应用代码

远端分支基线是上游最新版、本地是 4.12.0，**不要整分支 merge**，只拷新增/改动文件：

```bash
cd ~/Downloads/Y2A-Auto
# 从 fork 拉分支到临时目录（或 GitHub 网页下载分支 zip）
git clone -b feat/compilation --depth 1 https://github.com/lizhuo2021/Y2A-Auto.git /tmp/y2a-compilation
cp -r /tmp/y2a-compilation/modules/compilation modules/
cp /tmp/y2a-compilation/templates/compilation.html templates/
cp /tmp/y2a-compilation/static/compilation.js static/
cp /tmp/y2a-compilation/tests/test_compilation_*.py tests/
```

`docker-compose.yml` 只加 3 行（成品目录挂载），手动加，不要整文件覆盖：

```yaml
    volumes:
      # 合集成品目录（modules/compilation，默认 ~/Downloads/儿歌视频自媒体）
      - ${COMPILATION_OUTPUT_DIR:-${HOME}/Downloads/儿歌视频自媒体}:/app/compilation-output
    environment:
      - COMPILATION_OUTPUT_ROOT=/app/compilation-output
```

## 2. app.py / base.html 注册补丁（9 行，纯新增）

`app.py` 在 `login_required` 定义之后（`return decorated_function` 后）插入：

```python
# 视频合成页面（modules/compilation，阶段3）：Blueprint 注册，登录校验复用 login_required
from modules.compilation.routes import create_compilation_blueprint
app.register_blueprint(create_compilation_blueprint(login_required=login_required))
```

`templates/base.html` 在「人工审核」导航项之后插入：

```html
<li class="nav-item">
    <a class="nav-link {% if request.path.startswith('/compilation') %}active{% endif %}" href="{{ url_for('compilation.index') }}">
        <i class="bi bi-collection-play nav-icon"></i> 视频合成
    </a>
</li>
```

## 3. 配置确认（英文集字幕）

- 中文字幕默认不处理（英文歌直接出英文，靠 B站 AI 字幕）：英文集
  `subtitle_status=skipped`，标题/标签不带「中文字幕」，不拦截投稿；
  存量 pending 的集（如第2集）启动时自动迁移为 skipped。
- 恢复字幕链路：环境变量 `COMPILATION_ZH_SUBTITLES=1`（代码保留未删）。
  开启后 `YOUTUBE_AUTO_GENERATED_SUBTITLES_ENABLED` 必须开启，否则下载
  不带字幕、英文集合成会明确报错；翻译沿用 `SUBTITLE_OPENAI_*` 配置。
- 作者池 = YouTube 监控里配置的频道；wekiz 不在监控里就先加进去。

## 4. 导入旧 state 与存量池

```bash
docker compose up -d --build
docker exec y2a-auto python -m modules.compilation \
  --import-legacy downloads/wekizsong-daily/state.json
docker exec y2a-auto python -m modules.compilation \
  --catalog downloads/wekizsong-catalog.json --dry-run
```

核对 dry-run 输出：下一集的集号、语言、约 30 分钟、已用歌曲被排除。
8 首双语合集歌曲是否标 used，导入前先定（未定则可能重复选歌）。

## 5. 验收清单

- [ ] 打开 http://127.0.0.1:5050/compilation ，候选池能看到监控作者的歌
- [ ] 拖放排序、增删歌曲，总时长/预计标题实时更新；混排被拦截
- [ ] 合成一集英文的：成品五件套在 `~/Downloads/儿歌视频自媒体/<视频名>/`，
      metadata 里 subtitle_status=skipped（开字幕开关时为 done 且已烧录）
- [ ] 封面替换横 1600×1200 / 竖 1200×1600 校验生效
- [ ] 投稿信息复制：标题/分类27/标签/转载来源/抖音 5 话题带空格
- [ ] 投稿一集，B站转载来源与分类无误；标 published 后已用歌曲不再入选
- [ ] 合成一集中文的（字幕状态 not_needed）

## 6. 旧脚本归档（验收通过后执行，本步只写不做）

```bash
mkdir -p ~/Downloads/Y2A-Auto/scripts/archive
mv ~/Downloads/Y2A-Auto/scripts/wekizsong_daily_compilation.py \
   ~/Downloads/Y2A-Auto/scripts/archive/
# downloads/wekizsong-daily/ 与 wekizsong-catalog.json 保留作历史记录，不删
```

归档后同步更新《儿歌视频搬运与合集规范》：合集功能在 Y2A 内，每日旁聊先看合成页状态。
