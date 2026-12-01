# 图片 WebP 交付

静态目录和媒体目录中的 PNG、JPEG、GIF、BMP、TIFF 保留原文件，并生成 `<原文件名>.webp` 副本。
例如 `3v3车轮战.png.webp` 对应 `3v3车轮战.png`，不会与同名 JPEG 或已有 WebP 冲突。
Caddy 优先读取副本并返回 `Content-Type: image/webp`；不存在副本时仍读取原文件。
旧图片 URL、数据库路径、静态 manifest 及缓存规则保持兼容，SVG 等非位图资源继续使用原格式。
现有浏览器缓存不会被主动清除。

在收集静态文件、导入旧格式媒体或更新原图后运行：

```bash
python -m scripts.prepare_webp_images --root staticfiles --root media --auto-resize
python -m scripts.prepare_webp_images --root staticfiles --root media --apply --auto-resize
```

第一条只查看计划，第二条生成副本。默认转换保持像素尺寸和动画帧；附加 `--auto-resize` 时按目录显示尺寸约束媒体/静态副本上限（如 `media/items` 200px、`media/guests` 400px、`media/troops` 300px，保留需要像素轮廓检测的 `season-assets/` 与 `season-troops/` 原尺寸），默认质量 85。
副本嵌入源文件 SHA-256、尺寸上限和质量标识，重复执行跳过未变化的原图。
写入使用临时文件及原子替换，避免浏览器读到不完整内容。
门客、物品和兵种的 `WebPImageField` 会在表单上传或 `FieldFile.save()` 时自动转码，尺寸上限分别为 400、200、300 像素；读取历史 `.png`/`.jpg` 路径的 `.url` 时若同存储已存在对应 `.webp` 也会自动优先返回。YAML 配置导入统一通过 `resolve_image_source_path` 解析，源目录在 `.png` 与 `.webp` 之间替换无需批量修改 YAML。
Docker 入口在 `DJANGO_COLLECTSTATIC=1` 时自动生成静态/媒体副本；worker 不重复转换。
如需将线上数据库中遗留的非 WebP 或超尺寸媒体路径批量归一化，可执行幂等命令（默认预览，加 `--apply` 生效）：

```bash
python manage.py normalize_media_webp
python manage.py normalize_media_webp --apply
```

线上文件位于 `/root/code/runtime/staticfiles` 和 `/root/code/runtime/media`，
对应 Web 容器的 `/app/staticfiles` 和 `/app/media`。
旧镜像可通过 `docker exec code-web-1 python -m scripts.prepare_webp_images --root /app/staticfiles --root /app/media --apply`
运行新版脚本，不必重启应用。
先完成转换，验证 Caddy 配置，再平滑 reload；回退时恢复先前 Caddyfile 并 reload 即可。

2026-10-21 的 MySQL 扩容使用服务器 `.env.docker` 中的
`MYSQL_MEMORY_LIMIT=3072m`，并通过 `docker update --memory 3g code-db-1` 在线生效。
数据库容器原来的内存加 swap 合计限额 4 GiB 保持不变；没有调整缓冲池或重启数据库。
