# 精读可视化（Archify）

这份说明页由 [Archify](https://github.com/tt-a1i/archify) 3.3.2（Apache-2.0）生成，源稿是 `deepread.archify.md`，产物是 `frontend/public/visuals/deepread.html`（部署后 `/visuals/deepread.html`）。

## 重新生成

Archify 是可复现的构建工具，不需要常驻服务。把它的源码放在临时目录，运行 CLI 后把产物复制回 `frontend/public/visuals/`：

```bash
git clone --depth 1 https://github.com/tt-a1i/archify.git /tmp/archify
node /tmp/archify/archify/bin/archify.mjs doctor
node /tmp/archify/archify/bin/archify.mjs finalize explainer \
  docs/visuals/deepread.archify.md \
  frontend/public/visuals/deepread.html --json
```

`finalize` 应输出 `"status":"pass"`，`validate / deliver / check` 三个 gate 都为 pass。产物是单文件 HTML，不依赖运行时资源。

## 编辑约定

- 先改 `deepread.archify.md`，再重新 finalize；不要手改生成的 HTML。
- 页面里的实测数字是 2026-11-27/28 这次部署的快照；成本或模型变化时同步更新 scope 与 facts。
- 视觉验收用 `chrome-screenshot-qa`：桌面 1440×900、手机 390×844，检查 console / exception / 页面级横向溢出。
