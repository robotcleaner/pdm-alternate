# 售后替代料查找 · PDM 自动版（前端页面）

这是 PDM 售后替代料查找工具的**前端页面**。页面本身只是界面，实际工作由运行在局域网某台电脑上的本地 bot（FastAPI + Playwright）完成。

## 使用方法

1. 在一台能登录 PDM 的电脑上启动 bot：
   ```
   启动.bat        # 启动本地服务（端口 8848，已监听 0.0.0.0）
   ```
2. 本机访问：直接双击 `index.html` 或访问 `http://127.0.0.1:8848`
3. 外地同事访问（二选一）：
   - 打开页面后，点状态条右侧的「**设置后端地址**」，填入 bot 电脑的公网地址
     （如 `https://xxxx.cpolar.cn`，由 cpolar 内网穿透提供），页面会记住，之后直接用：
     ```
     https://robotcleaner.github.io/pdm-alternate/
     ```
   - 或在链接后加参数：`https://robotcleaner.github.io/pdm-alternate/?api=https://<隧道地址>`

## 注意

- 本仓库仅包含前端页面；bot 服务端、配置与凭据均在本地，不会上传。
- 外地访问需 bot 电脑保持开机并运行穿透隧道；链接请只发给可信同事。
