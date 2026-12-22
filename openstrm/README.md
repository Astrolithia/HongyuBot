# 仅同步本次整理的 STRM 和字幕

适用于 OpenStrm v2.33.0 的 OpenList 本地路径任务。该版本的 `/api/startTask` 只接收任务 ID，会枚举整库，因此这个小服务直接使用同版本镜像中的 `planSync` 和 `downloadOrCreateStrm`，不启动第二个 OpenStrm 网页服务或定时任务。它不是 OpenStrm 官方 HTTP API。升级镜像前需重新验证模块和数据库接口。

## 媒体服务器

1. 已有 OpenStrm 任务应从 `115/Anime`、`115/Film` 分别同步到 `Anime`、`Film`。本地模式、关闭整理和路径编码，不使用 OpenStrm 的 302，输出内容为 `/115/...`。原定时任务保留。Emby 需要能读取对应目录，且 `/Items` 的 `MediaSources.Path` 应返回实际的 `/115/...` 路径。
2. 将本目录的两个文件部署到媒体服务器，创建只允许部署用户读取的 `.env`，填写以下值。服务用户需要能读取 OpenStrm 的配置目录和写入两个输出目录。OpenList 的凭证仅在媒体服务器使用；`fs/list` 强制刷新缓存需要目标路径刷新权限。不要把 OpenList 管理令牌提供给机器人。

```dotenv
OPENSTRM_IMAGE=indown/openstrm:v2.33.0
OPENSTRM_CONFIG=/path/to/openstrm/config
ANIME_DIR=/path/to/Anime
FILM_DIR=/path/to/Film
SYNC_UID_GID=1000:1000
MEDIA_NETWORK=existing-media-network
INGRESS_NETWORK=existing-proxy-network
OPENLIST_URL=http://openlist:5244
OPENLIST_TOKEN=
SYNC_TOKEN=
```

3. `SYNC_TOKEN` 使用独立的随机值。`docker compose up -d` 后只让反代把机器人的 HTTPS POST 请求转发至 `http://hongyu-sync:9092/sync`，保留 `Authorization`，不要公开 9092、OpenStrm 面板或 OpenList 管理接口。可先将输出挂载到测试目录，验证后切回正式目录。服务只读挂载配置，并在临时目录中为 OpenStrm 模块创建运行快照；修改 OpenStrm 下载配置后重新启动此服务。

## 机器人

在 HongyuBot 的 `.env` 设置 `OPENSTRM_SYNC_URL`（完整 HTTPS 地址，含路径）、`OPENSTRM_SYNC_TOKEN`（与这里的 `SYNC_TOKEN` 相同）、`EMBY_MEDIA_ROOT`（Emby 容器内 `Anime` 和 `Film` 的共同父目录），重新创建机器人容器。Emby 应用密钥需允许 `Items/{Id}/Refresh` 和 `Library/Media/Updated`。核验成功后的按钮使用 `EMBY_URL`，不使用 API 地址。

机器人只提交实际移动的正片和配套字幕，按精确路径核实，不做整库清理。已存在的异名版本不覆盖；同名换扩展名时，只有旧路径已从 115 目录消失才更新 STRM。范围冲突、服务超时或核验不符时不会报告已入库。Emby 接受变更通知不表示扫描已经结束；新作品还需等待媒体库监控延时及元数据匹配。同步队列和等待中的卡片不跨机器人重启恢复，日常定时任务仍独立运行。
