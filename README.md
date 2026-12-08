# 网络舆情智能预警平台

采集多源舆情数据，用本地文本分类模型判断情感倾向与预警等级，低置信度转人工研判。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 信息源管理 | `source` | 信息源 | 源名称、源类型、URL |
| 采集任务 | `crawl` | 采集任务 | 任务名称、信息源、关键词 |
| 舆情收录 | `inbox` | 舆情条目 | 标题、来源、URL |
| 情感模型 | `model` | 模型版本 | 模型名称、算法类型、训练样本数 |
| 情感分析 | `predict` | 分析结果 | 舆情编号、预测情感、置信度 |
| 预警规则 | `rule` | 预警规则 | 规则名称、触发条件、预警等级 |
| 预警事件 | `alert` | 预警事件 | 事件编号、舆情编号、预警等级 |
| 专题追踪 | `topic` | 专题 | 专题名称、关键词组合、创建日期 |
| 人工研判 | `review` | 研判记录 | 舆情编号、研判人、研判意见 |
| 复核任务 | `task` | 复核单 | 任务编号、舆情编号、复核原因 |
| 标签字典 | `label` | 标签 | 标签名称、标签类别、判定说明 |
| 关键词库 | `keyword` | 关键词 | 关键词、词性、权重 |
| 舆情报告 | `report` | 舆情报告 | 报告名称、报告周期、统计范围 |
| 趋势分析 | `trend` | 趋势数据 | 分析日期、话题名称、热度值 |
| 标注反馈 | `feedback` | 标注记录 | 舆情编号、原始预测、人工标注 |
| 模型重训 | `retrain` | 训练记录 | 训练编号、训练样本、训练日期 |
| 敏感词管理 | `sensitive` | 敏感词 | 敏感词、级别、启用日期 |
| 竞品分析 | `compete` | 竞品档案 | 竞品名称、监测关键词、最新动态 |
| 信源核验 | `verify` | 核验记录 | 信息源编号、核验日期、核验方式 |
| 监控面板 | `dashboard` | 统计指标 | 统计日期、指标名称、指标值 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。

## 独立研判台版本发布契约（`/desk/`）

`frontend/public/desk/` 是独立研判台（根路径 `/` 的 Vue 概览页会 `replace` 到 `/desk/index.html`）。
它已从「同名静态文件直接覆盖」迁移为**可验证的版本发布契约**：

- **稳定书签地址不变**：`/desk/`、`/desk/index.html`、`/desk/main.js`、`/desk/client.js` 始终有效；
  同一逻辑地址的字节随发布变化时，响应头携带 `X-Desk-Release`、`X-Desk-Module-Version`、
  `X-Content-Sha256`、`ETag`，并由 `GET /api/desk/contract` 给出每个发布的 sha256/体积与兼容矩阵。
  **文件名相同不代表资源相同**，必须以版本号 + 摘要判定。
- **不可变版本化副本**：`/desk/releases/v1.0.0/`（旧书签版，绿色主题，旧 `/api/triage/*` 字段）、
  `/desk/releases/v2.0.0/`（首个契约版）、`/desk/releases/v2.1.0/`（仅升级客户端依赖 `client.js` 2.1.0，
  入口 `main.js` 仍为 2.0.0；矩阵声明 `entry 2.0.0 + client 2.1.0` 兼容，而 `entry 2.0.0 + client 1.0.0` 不兼容）。
  版本化资源带 `Cache-Control: immutable`。
- **同一文档不静默混用**：入口动态载入客户端命名空间并做版本握手；检测到不兼容组合（如新入口 +
  缓存/迟到的旧 `client.js`）立即显示拦截闸门、阻止预测/签回、写 `resource_mismatch` 审计事件，
  并可一键锁定匹配的版本化集合重载；会话钉选（`sessionStorage.desk.pin` 指向 `v<version>` 目录段）
  保证中断重试/刷新仍用同一版入口与依赖。
- **版本选择同步诊断清单**：每次契约预测/签回都记录 `release/entry/client/dict` 版本与幂等键；
  `GET /api/desk/diagnostic[?session_id=]` 聚合 10 项诊断清单、会话实际响应版本、下载记录、
  预测依赖、签回凭证、案件名额、待接续登记与审计事件。独立页面：`/desk/diagnostic.html?sid=...&case=...`。
- **签回凭证与唯一名额仲裁**：每次签回签发 `SB-YYYYMMDD-####` 签回号并保存实际请求字段；
  同一本案（由文本 sha256 派生 `CASE-<hash>`）在回滚期可同时持有旧/新两版有效凭证，
  后端每案只有 1 个兼容续办名额。`POST /api/desk/arbitrate` 按
  `受理进度降序 → 字典兼容 rank 降序 → 签回时间升序 → 签回号升序` 确定性判定；
  `POST /api/desk/continuation/resolve` 完成「交付名额 → 本案结清 → 落败凭证登记待接续」；
  `POST /api/desk/reconcile` 凭签回号与实际请求字段核对剩余义务。所有写接口支持幂等键，
  中断重试不会重复提交已保存标签。
- **发布/回滚控制**：`POST /api/desk/admin/activate {"version":"1.0.0|2.0.0|2.1.0"}`
  切换稳定地址 `/desk/main.js|client.js|desk.css` 解析到的发布（后端同源送达时同地址字节随之切换）。
- 后端在 `app/desk.py`（路由前缀 `/api/desk`，并直接挂载 `/desk` 静态送达）；
  制品权威树在 `frontend/public/desk/`，`python3 scripts/build_desk_assets.py` 会生成版本快照并同步到
  `backend/app/desk_assets/`（后端容器无 frontend 目录时使用）。

### 常用接口

| 方法与路径 | 作用 |
| --- | --- |
| `GET /api/desk/contract` | 发布契约：版本、资源 sha256、兼容矩阵、字典、仲裁规则 |
| `GET /api/desk/resource-identity?url=/desk/client.js` | 某逻辑资源当前版本与字节摘要 |
| `POST /api/desk/admin/activate` | 发布/回滚切换激活版本 |
| `POST /api/desk/sessions`、`POST /api/desk/sessions/{sid}/observe` | 会话建档与实际版本观测 |
| `POST /api/desk/downloads`、`GET /api/desk/downloads` | 下载记录上报/查询（按会话/版本分清） |
| `POST /api/desk/predict`、`POST /api/desk/review` | 契约预测/签回（带依赖版本与幂等键，签发签回号） |
| `POST /api/desk/credentials/register` | 旧版入口用旧字段签回后登记凭证 |
| `POST /api/desk/arbitrate`、`POST /api/desk/continuation/resolve` | 名额仲裁判定 / 一体化续办结清 |
| `POST /api/desk/recovery`、`POST /api/desk/reconcile` | 单凭证恢复 / 剩余义务核对 |
| `GET /api/desk/diagnostic`、`/desk/diagnostic.html` | 诊断清单 JSON 与页面 |

### 一键验证

```bash
# 后端单元/契约测试（24 基线 + 5 契约）
cd backend && .venv/bin/python -m pytest tests/ -q

# 前端类型检查与生产构建（public/desk 会原样进入 dist/desk）
cd frontend && npm run build

# 启动两个服务（或分别用 scripts/run_backend.sh、scripts/run_frontend.sh）
make backend   # :8000
make frontend # :5173

# 浏览器全场景 E2E（46 项断言：缓存旧依赖拦截、双版预测签回、仲裁/待接续、
# 中断幂等重试、回滚书签与会话版本追溯），需系统 chromium 与 /opt/fe29-browser 的 playwright
/opt/fe29-browser/bin/python verify/e2e_desk_contract.py
```
