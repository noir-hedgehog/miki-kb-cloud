# 录播知识库 · 云版（miki-kb-cloud）

把本地录播转写知识库发布成一个**独立、可自部署**的网站：只放 B 站外链，字幕、说话人、总结全部落 SQLite，打开网页就能校对。

- **只保留 B 站链接**：视频不落地，统一用 `player.bilibili.com` 外链播放器；点字幕时间戳按 `&t=秒` 定位
- **SQLite 落库**：视频（BV 号 / 分P / 链接）、字幕、说话人、说话人映射、内容总结、编辑审计
- **在线校对**：改字幕、指定说话人、批量替换，即时写库并留审计日志
- **增量同步**：本地转写/总结有更新时只推变化的视频；**云端人工校对过的内容不会被后续同步覆盖**
- **零依赖**：纯 Python 标准库，单个 Docker 容器即可部署

## 目录

```
.
├── server.py            # HTTP 服务（前台页面 + JSON API）
├── db.py / schema.sql   # SQLite 结构与公共工具
├── importer.py          # 同步包 <-> 数据库（导入与增量共用）
├── import_kb.py         # 从本地文件版知识库首次全量导入
├── sync_package.py      # 打增量同步包，可 --push 直接推云端
├── smoke_test.py        # 冒烟测试
├── Dockerfile / docker-compose.yml
└── data/                # kb.sqlite3、outbox/、sync_state.json（.gitignore 已排除）
```

## 一、本地跑起来

```bash
# 1) 首次导入（需要一份文件版知识库，含 dashboard.json 和各视频目录）
python import_kb.py --kb /path/to/knowledge-base

# 2) 起服务
KB_SYNC_TOKEN='换成你的口令' python server.py --port 8080 --db data/kb.sqlite3
```

打开 <http://127.0.0.1:8080/> ：

- 首页：视频列表（按日期倒序）、搜标题/视频ID/BV号、按月份筛选、点 `▶` 弹 B 站播放器
- 详情页 `/v/<视频ID>`：左侧 B 站播放器 + 内容总结 + 说话人筛选 + 批量替换；右侧字幕流
  - 点时间戳 → 播放器按 `t=` 重新加载到该时间点（外链播放器不能无缝 seek，属预期）
  - 点某行文字 → 就地编辑，`Ctrl+Enter` 保存（写库）
  - 点说话人 → 选已有说话人 / 新建（像素头像按名字自动生成，同名同头像）
  - 左侧说话人条（chip）和右侧每行头像**用同一套映射和同一个配色**：点 chip 筛选该说话人的字幕，
    点 chip 上的 ✎ 直接给这个标签改名/指定说话人
  - 头像颜色按「本视频里出现的说话人顺序」用黄金角均匀分配，不同说话人不会撞色；
    两个标签映射到同一个名字时共用同一个头像和颜色
  - 「在B站打开当前时间点 ↗」「复制当前时间点」按当前秒数生成链接

### 文件版知识库格式

`import_kb.py` 读取的目录结构（有的话就用，没有就跳过）：

```
knowledge-base/
├── dashboard.json              # [{id, title, date, duration_min, chars, bvid, page, bili_embed, bili_page_url}]
├── speakers.json               # {名字: {seed, avatar}}
├── speaker_map.json            # {视频ID: {spk标签: 说话人名字}}
└── <视频ID>/
    ├── transcript.json         # {segments: [{start, end, text, raw}]}
    ├── transcript_spk.json     # 可选，含说话人分离结果：segments[].spk
    └── summary.md
```

## 二、部署到云

```bash
export KB_SYNC_TOKEN='换成你的强口令'
docker compose up -d --build
# 数据在 ./data/kb.sqlite3，容器重启不丢
```

首次部署后，在**本地**把数据推上去（只推一次全量）：

```bash
python sync_package.py --kb /path/to/knowledge-base --all \
    --push https://你的域名 --token "$KB_SYNC_TOKEN"
```

之后每次有新转写/总结，**只推增量**：

```bash
python sync_package.py --kb /path/to/knowledge-base --push https://你的域名 --token "$KB_SYNC_TOKEN"
```

- 「需要同步」按每个视频 `transcript*.json` / `summary.md` 的 mtime+size 指纹判断，没变就不发包
- **云端人工校对过的内容优先**：`edited=1` 的字幕、说话人映射在收到同步包时整条跳过，不会被覆盖；
  说话人映射的「删除」也只会清理 `edited=0` 的自动行（本地不再出现的标签），人工指定的保留。
  映射有增删时用 `--all` 发一次全量包，云端才能对比出哪些标签已删除。
- 同步包同时落盘到 `data/outbox/sync_<时间>.json`；云端也可手工收包：`POST /api/sync/apply`（`Authorization: Bearer <token>`，body 即同步包）
- 部署后把地址和 token 写进 `data/sync_target.json`，以后 `python sync_package.py --kb ...` 不带参数就会自动推：

```json
{"push": "https://kb.example.com", "token": "你的口令"}
```

### 反向代理 / HTTPS

建议用 Caddy 自动签证书：

```
kb.example.com {
    reverse_proxy kb-cloud:8080
}
```

**访问控制**：服务本身没有账号体系（页面和写接口默认对访问者开放）。放到公网时**务必**在反代上加一层鉴权：

```
kb.example.com {
    basic_auth {
        user $2a$14$<caddy hash-password 生成的哈希>
    }
    reverse_proxy kb-cloud:8080
}
```

或者只在内网 / Tailscale 里开。`KB_SYNC_TOKEN` 只保护同步接口，不保护前台编辑接口。

## 三、数据模型

| 表 | 内容 |
|---|---|
| `videos` | id、av 号、BV 号、分P、标题、日期、时长、字数、总结、B站播放器/网页链接、源指纹 |
| `segments` | 每个视频的字幕行：`seq`、起止秒、文本、原始文本、分离标签 `spk`、`edited`（用户改过=1） |
| `speakers` | 说话人：名字（唯一）、头像种子、自定义头像 data URL |
| `video_speakers` | 某视频里 `spk` 标签 → 说话人；`edited` 标记用户指定过 |
| `edits` | 所有在线修改的审计日志 |
| `meta` | 同步/导入时间等 |

**覆盖保护**：`apply_bundle()` 写库时跳过 `edited=1` 的字幕行和说话人映射，
所以「重新导入」或「推同步包」都不会把网页上的人工校对冲掉（`smoke_test.py` 就在测这个）。

## 四、接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/videos?q=&date=&limit=&offset=` | 列表 + 全站统计 |
| GET | `/api/v/<id>` | 详情：视频 + 字幕 + 说话人 + 映射 |
| GET | `/api/speakers` | 说话人列表 |
| GET | `/api/stats` | 统计 |
| POST | `/api/v/<id>/segment` `{seq,text}` | 改一条字幕 |
| POST | `/api/v/<id>/speaker` `{spk,name}` | 指定说话人（应用到全视频该标签） |
| POST | `/api/v/<id>/replace` `{find,repl}` | 批量替换 |
| POST | `/api/speakers` `{name,seed?,avatar?}` | 新建说话人 |
| POST | `/api/sync/apply` | 接收同步包（Bearer token），增量入库 |
| GET | `/api/sync/edits?since=&limit=&kind=` | 导出人工修改记录（Bearer token）：审计流水 + 已校对字幕的「识别原文→现在文字」+ 已改说话人映射 |

### 边校对边攒词库（人工 diff → 热词）

线上每次改字幕都会写进 `edits` 表（`old_value`/`new_value`），`segments.raw` 还保留着 ASR 原始文本。
本地可以定期把这些 diff 拉回来，提炼成「识别误听 → 正确写法」的候选词条：

```bash
# 拉取 + 分析（写 cloud/data/edits/edits_*.json 和 pipeline/corrections_candidates.json）
python ../pipeline/pull_edits.py --all

# 站点在 basic_auth 反代后面时（Authorization 头被反代占用），用 --basic 过反代，
# 同步口令改走 ?token= 查询参数：
python ../pipeline/pull_edits.py --all --basic 'user:pass'

# 把出现 ≥2 次的候选并进纠错表；把短词候选追加到 pipeline/hotwords.txt（下次转写解码时生效）
python ../pipeline/pull_edits.py --all --apply --apply-hotwords

# 再回刷存量转写稿（不重新识别），然后重新同步云端
python ../pipeline/fix_transcripts.py
python sync_package.py --kb ../knowledge-base
```

同步口令在 `/api/sync/apply`、`/api/sync/edits` 上支持三种位置：`Authorization: Bearer <token>`、
`X-Sync-Token: <token>`、`?token=<token>`（后两种用于反代已占用 Authorization 头的场景）。

环境变量：

| 变量 | 说明 |
|---|---|
| `KB_DB` | 数据库路径（默认 `data/kb.sqlite3`） |
| `KB_SITE_TITLE` | 站点标题（默认「录播知识库」） |
| `KB_SYNC_TOKEN` | 设置后 `/api/sync/apply`、`/api/sync/edits` 必须带 Bearer token |
| `KB_READONLY=1` | 只读模式，禁用所有写接口 |
| `KB_CLIENT_TAG` | 写进审计日志的客户端标记 |

## 五、开发 / 测试

```bash
python smoke_test.py                      # 冒烟测试
python -m py_compile *.py                 # 语法检查
docker build -t kb-cloud .                # 构建镜像
```


## License

MIT