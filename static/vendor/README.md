# static/vendor/ — 随包前端资源

放**不入库**的第三方前端资源，由 `scripts/fetch_tools.ps1` 下载。

| 目录 | 内容 | 缺失后果 |
|---|---|---|
| `fontawesome/` | Font Awesome 6.4.0 的 `css/` 与 `webfonts/` | 页面自动回退到 cdnjs；**离线环境下图标不显示**（功能不受影响） |

车间里的电脑经常没有外网，因此交付产物应当带上这份副本：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\fetch_tools.ps1
```

`static/index.html` 里的 `<link>` 先指向本地副本，加载失败才回退 CDN，
两种情况都不需要改代码。
