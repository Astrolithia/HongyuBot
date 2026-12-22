# HongyuBot · 紅玉

自用 Telegram 机器人：查询 Emby 片库、推送新入库内容、搜索 Anime Garden 和 Nyaa，并跟踪 115 云下载。

## 启动

需要 Docker Compose、Telegram Bot、Emby 和独立的 [115 开放平台](https://open.115.com/) 应用。先在 115 网盘建好目标文件夹，默认是 `/云下载`。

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
| `DRIVE115_APP_ID` | 自己申请的 115 App ID |
| `DRIVE115_DIR` | 115 网盘内路径，不包含 OpenList 挂载名 |

在自己的终端执行，扫描显示的二维码并在 115 App 中确认：

```sh
docker compose build
docker compose run --rm hongyubot python drive115.py
docker compose up -d
```

授权结果保存在 `data/115-token.json`，机器人会自动刷新。重新授权前先停止运行中的机器人。不要把 `.env` 或 `data/` 发布到仓库。

## 使用

- `/ag 关键词`、`/nyaa 关键词`：搜索并选择下载，也可以直接发送磁力链接或 `.torrent` 文件。
- `/dl`：查询当前下载。进度更新在原消息上，完成时另发通知。
- `/history`：查看最近 15 条下载记录，包括尚未结束的任务。
- `/115`：查看已用容量、剩余空间和离线配额。
- `/search`、`/latest`、`/random`、`/next`、`/now`、`/stats`：查询 Emby。

`10008` 表示 115 已存在同一任务。机器人按 BTIH 核对任务，不按文件名猜测完成状态。提交超时后只查询，不自动重复提交。没有返回百分比时不显示虚构进度。

## 从 emby2tg 迁移

停掉旧实例后沿用原来的 `data/`（包括 `state.json`、`offline.json`），同一 Bot Token 不要同时启动两个轮询实例。新任务及进度保存在 `data/downloads.sqlite3`。首次启动会导入现有的 OpenList 任务，不会重新提交，也不会重置 Emby 推送游标。

旧记录只有 OpenList ID、没有 BTIH，不能还原真实百分比。要继续跟踪它们，请在 `.env` 保留原 `OPENLIST_URL`、`OPENLIST_USER`、`OPENLIST_PASS` 及原有目录等设置。未设置 `DRIVE115_APP_ID` 时，新任务仍走原 OpenList 路径；配置独立授权后，新任务只走 115 开放平台。

## 测试

```sh
python -m unittest discover -s tests
```

测试使用模拟响应和临时数据库，不会发送 Telegram 消息或提交下载。115 接口和任务匹配参考 [Telegram-115bot](https://github.com/qiqiandfei/Telegram-115bot/tree/461a58f)。
