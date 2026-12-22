# HongyuBot · 紅玉

自用 Telegram 机器人：查询 Emby 片库、推送新入库内容、搜索 Anime Garden 和 Nyaa，并跟踪 115 云下载。

## 启动

需要 Docker Compose、Telegram Bot 和 Emby。115 可选择手动导入令牌或使用自己的 App ID 扫码授权。先在 115 网盘建好目标文件夹，默认是 `/云下载`。

```sh
cp .env.example .env
```

在 `.env` 中填写：

| 配置 | 用途 |
| --- | --- |
| `TG_TOKEN` | Telegram Bot Token |
| `TG_CHAT_ID` | Emby 入库推送的频道或聊天 ID |
| `OWNER_ID` | 允许操作机器人的 Telegram 用户数字 ID |
| `EMBY_URL` | Emby 网页入口（HTTPS，不带 `/emby`） |
| `EMBY_API_URL` | 可选，单独的 Emby API 入口；默认使用 `EMBY_URL` |
| `EMBY_API_KEY`、`EMBY_USER` | Emby API 密钥、查询观看记录的用户名 |
| `DRIVE115_APP_ID` | 手动导入时留空；扫码时填写自己的 115 App ID |
| `DRIVE115_DIR` | 115 网盘内路径，不包含 OpenList 挂载名 |

执行 `docker compose build`，然后任选以下一种方式授权。更换授权前先执行 `docker compose stop hongyubot`。

### 方式一：手动导入令牌

将 `DRIVE115_APP_ID` 留空。可使用 [OpenList Token](https://api.oplist.org/) 获取的、专供 HongyuBot 的 115 Open 令牌。不要复制正在挂载的同一对令牌。根据 [OpenList 文档](https://doc.oplist.org/guide/drivers/115_open)，同一账号在同一应用第三次获取刷新令牌可能导致最早一份失效。

```sh
docker compose run --rm hongyubot python drive115.py --import-token
```

按提示依次输入同一次授权的 Access Token 和 Refresh Token（输入不回显）。导入只验证任务列表读取权限，不提交下载、不刷新令牌；验证失败不会覆盖原文件。刷新令牌是否匹配要到首次刷新才能确认。

### 方式二：独立应用扫码

在 [115 开放平台](https://open.115.com/) 申请应用，填写 `DRIVE115_APP_ID`，运行以下命令并用 115 App 扫码确认：

```sh
docker compose run --rm hongyubot python drive115.py
```

授权成功后执行 `docker compose up -d`。两种方式都使用 `data/115-token.json` 保存并自动更新令牌。不要把 `.env` 或 `data/` 发布到仓库。

### TMDB 作品识别与命名预览（可选）

在终端隐藏输入自己的 TMDB v3 API Key 或 API Read Access Token。只读验证通过后才保存至 `data/tmdb.key`，不需要放入命令行、环境变量或仓库。

```sh
docker compose run --rm --no-deps hongyubot python tmdb.py --import-key
docker compose run --rm --no-deps hongyubot python tmdb.py --type tv --search '剧名'
```

从候选中确认作品 ID 后，用 `--type tv --preview 作品ID --season 1 '剧名.S01E01.mkv'` 或 `--type movie --preview 作品ID '电影.mp4'` 替换查询参数；电影可在文件名前加 `--edition 加长版`。剧集使用整部作品的首播年份并核对指定季度集号。这些命令只预览输入的文件名，不读取或整理网盘，不会触发 Emby 扫描。

This product uses the TMDB API but is not endorsed or certified by TMDB.

## 使用

- `/ag 关键词`、`/nyaa 关键词`：搜索并选择下载，也可以直接发送磁力链接或 `.torrent` 文件。
- `/dl`：查询当前下载。同一条消息会更新查重、目录确认、提交和下载进度，完成时另发一次通知。卡片只显示实际观测到的阶段和百分比。
- `/history`：查看最近 15 条下载记录，包括尚未结束的任务。
- `/115`：查看已用容量、剩余空间和离线配额。
- `/search`、`/latest`、`/random`、`/next`、`/now`、`/stats`：查询 Emby。

`10008` 表示 115 已存在同一任务。机器人按 BTIH 核对任务，不按文件名猜测完成状态。提交超时后只查询，不自动重复提交。没有返回百分比时不显示虚构进度。

## 从 emby2tg 迁移

停掉旧实例后沿用原来的 `data/`（包括 `state.json`、`offline.json`），同一 Bot Token 不要同时启动两个轮询实例。新任务及进度保存在 `data/downloads.sqlite3`。首次启动会导入现有的 OpenList 任务，不会重新提交，也不会重置 Emby 推送游标。

旧记录只有 OpenList ID、没有 BTIH，不能还原真实百分比。要继续跟踪它们，请在 `.env` 保留原 `OPENLIST_URL`、`OPENLIST_USER`、`OPENLIST_PASS` 及原有目录等设置。只有未设置 `DRIVE115_APP_ID` 且没有 `data/115-token.json` 时，新任务才走原 OpenList 路径；启用任一种授权后，新任务只走 115 开放平台。

## 测试

```sh
python -m unittest discover -s tests
```

测试使用模拟响应和临时数据库，不会发送 Telegram 消息或提交下载。115 接口和任务匹配参考 [Telegram-115bot](https://github.com/qiqiandfei/Telegram-115bot/tree/461a58f)。
