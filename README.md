# Lume Wallpaper Catalog

Lume Desktop 方案 A 的离线 4K 壁纸索引仓库。通过 GitHub Actions 每天定时抓取并校验多源 4K+ 动态/静态壁纸，自动生成静态索引 `videos.json`、`images.json` 和 Apple Aerials WebP 缩略图，发布到 `gh-pages` 分支，供客户端通过 **jsDelivr / GitHub Pages** 毫秒级拉取。

## 已集成壁纸源

### 动态壁纸 (`videos.json`)
- **Apple Aerials 全世代（tvOS 11/12/13/15/16/26 + macOS 14/15）**：原盘 4K 60/120/240fps HEVC 高码率航拍，由 Actions 自动用 `ffmpeg` 抽帧生成 `thumbs/*.webp` 预览图。
- **Pexels 4K Video API**（需配置 `PEXELS_API_KEY`）：原生 3840×2160 高码率 MP4，免费额度 20,000 次/月。
- **Pixabay 4K Video API**（需配置 `PIXABAY_API_KEY`）：3840×2160 MP4。
- **MotionBGs 4K**：离线温和翻页抓取（默认最多 80 页），不再受客户端 12 页硬编码限制。
- **GitHub 社区 4K 动态壁纸仓**：`adiambassador/wallpapers`（可在 `scripts/build_catalog.py` 的 `GITHUB_VIDEO_REPOS` 中继续追加任意公开仓库）。

### 静态壁纸 (`images.json`)
- **Wallhaven 4K+**（`atleast=3840x2160`）
- **Bing UHD**（多区域 4K 每日壁纸）
- **Awesome_Wallpapers**（GitHub 社区 4K/5K/8K 精选）

## 3 步部署上线

1. **创建公开仓库并推送**
   将本目录推送到你的 GitHub 公开仓库（例如 `<你的用户名>/lume-wallpaper-catalog`）。
2. **（可选但推荐）配置 API Secrets**
   在仓库 `Settings -> Secrets and variables -> Actions` 中添加：
   - `PEXELS_API_KEY`（前往 [Pexels API](https://www.pexels.com/api/) 免费申请）
   - `PIXABAY_API_KEY`（前往 [Pixabay API](https://pixabay.com/api/docs/) 免费申请）
3. **手动触发首次构建**
   进入仓库 `Actions -> Build and Publish Lume Wallpaper Catalog -> Run workflow`。构建完成后会自动生成 `gh-pages` 分支，即可通过以下地址访问：
   - jsDelivr CDN：`https://cdn.jsdelivr.net/gh/<你的用户名>/lume-wallpaper-catalog@gh-pages/videos.json`
   - GitHub Pages：`https://<你的用户名>.github.io/lume-wallpaper-catalog/videos.json`

## 客户端对接

在 `native-rebuild/core/wallpaper/catalog.h` 中将 `kOfficialCatalogUrl` 和 `kStaticCatalogUrl` 里的 `lume-desktop/lume-wallpaper-catalog` 替换为你的 `<你的用户名>/lume-wallpaper-catalog`，重新编译即可。

开发/测试阶段无需重编译，直接设置环境变量即可切换索引地址：

```powershell
$env:LUME_CATALOG_BASE_URL = "https://cdn.jsdelivr.net/gh/<你的用户名>/lume-wallpaper-catalog@gh-pages"
```
