# TP2V ↔ 模型后端接口说明（当前：Sulphur3）

本文档梳理 **tp2v** 与当前推理后端 **Sulphur3（ComfyUI `:8188`）** 之间的接口与耦合点，并标出换模型时：

| 标记 | 含义 |
|------|------|
| **通用** | 协议层可复用；若新模型仍走 ComfyUI，通常只需改 URL / 工作流 |
| **替换 API** | 换模型时必须换成新模型对应的 HTTP/WS/脚本入口 |
| **改代码** | 节点 ID、字段语义、帧数公式等与 Sulphur/MiniMaxH3 绑定，需改适配逻辑 |

> 当前默认配置见 `config.json`：`comfy_url`、`sulphur_service`、`workflow_path`。

---

## 1. 架构分层

```
浏览器 / 前端 (static/)
        │  tp2v 自身 REST（与模型无关）
        ▼
   FastAPI (app/main.py)
        │
        ├─ sulphur_ctl  ──► Sulphur service.sh（启停进程）      【Sulphur 专属】
        │
        └─ comfy_client ──► ComfyUI HTTP + WebSocket           【协议可通用】
                    │
                    └─ workflow JSON + 节点 patch               【模型专属】
                           MiniMaxH3ImageToVideo 等
```

业务任务队列（`app/jobs.py`）只调用 `run_one_i2v(...)`，不直接碰 Comfy 细节；换模型时优先保证该函数语义不变。

---

## 2. 配置项（换模型入口）

| 配置键 | 当前值（示例） | 分类 | 说明 |
|--------|----------------|------|------|
| `comfy_url` | `http://127.0.0.1:8188` | **替换 API** | 新模型服务基址；若非 ComfyUI 则整段客户端需重写 |
| `sulphur_service` | `../models/Sulphur3-uncensored/service.sh` | **替换 API** | 模型进程 `start/stop/status` 脚本路径 |
| `workflow_path` | `workflows/sulphur3_webui_video_api.json` | **替换 API** + **改代码** | 新模型工作流；节点 ID/字段变化时还要改 `_patch_workflow` |
| `fps` / `default_seconds` / `default_size` / `video_timeout` | 24 / 15 / `864x480` / 1800 | **可能改代码** | 分辨率白名单、帧数公式可能随模型约束变化 |

相关代码：`app/config.py`、`config.json`。

---

## 3. tp2v 对外暴露、代理到模型的 HTTP 接口

这些是 **tp2v 自己的 REST**，前端直接调用；内部再转发到 Sulphur/Comfy。

### 3.1 进程与健康（绑定 Sulphur 脚本）

| tp2v 路由 | 实现 | 下游 | 分类 | 换模型注意 |
|-----------|------|------|------|------------|
| `GET /api/health/comfy` | `sulphur_ctl.sulphur_status` | `service.sh status` + `GET {comfy_url}/system_stats` + `/queue` | **替换 API** | 新模型需提供等价启停/健康探测；前端状态文案现写死 “Sulphur” |
| `POST /api/sulphur/start` | `sulphur_ctl.sulphur_start` | `service.sh start` | **替换 API** | 路径名、脚本协议（`start\|stop\|status`）均 Sulphur 专属 |
| `POST /api/sulphur/stop` | `sulphur_ctl.sulphur_stop` | `service.sh stop` | **替换 API** | 同上 |

实现文件：`app/sulphur_ctl.py`。脚本约定：在模型目录执行 `service.sh {start|stop|status}`，并以 Comfy `/system_stats` 为健康条件。

### 3.2 Comfy 队列与中断（ComfyUI 协议）

| tp2v 路由 | 下游 Comfy API | 分类 | 换模型注意 |
|-----------|----------------|------|------------|
| `GET /api/comfy/queue` | `GET /queue` | **通用**（Comfy） | 非 Comfy 后端需换成新队列查询 API，并改前端队列面板 |
| `POST /api/comfy/queue/clear` | `POST /queue` `{"clear": true}` | **通用**（Comfy） | 同上 |
| `POST /api/comfy/queue/delete` | `POST /queue` `{"delete": [prompt_ids]}` | **通用**（Comfy） | 同上 |
| `POST /api/comfy/interrupt` | `POST /interrupt` | **通用**（Comfy） | 同上 |
| `POST /api/comfy/interrupt_and_clear` | interrupt + clear | **通用**（Comfy） | 同上 |

实现：`app/comfy_client.py`、`app/main.py`。

> **队列摘要硬编码**：`_summarize_queue_item` 从节点 `"131"` 读 `prompt/length/width/height`，从 `"92"` 读 `filename_prefix`。换工作流节点编号后必须 **改代码**，否则队列 UI 摘要为空/错乱。

---

## 4. comfy_client 调用的下游 API 全表

生成主路径均在 `app/comfy_client.py`。

| 用途 | 方法 / 路径 | 分类 | 说明 |
|------|-------------|------|------|
| 健康检查 | `GET /system_stats` | **通用**（Comfy） | `comfy_reachable()` |
| 上传首/尾帧图 | `POST /api/upload/image`（multipart，`type=input`） | **通用**（Comfy） | 返回 `name` 写入工作流 LoadImage |
| 提交生成 | `POST /prompt` `{"prompt": workflow, "client_id": ...}` | **通用**（Comfy） | body 内 workflow **模型专属** |
| 进度 / 完成 | WebSocket `/ws?clientId=`（`progress` / `executing` / `execution_error` / `status`） | **通用**（Comfy） | 非 Comfy 需另做进度协议 |
| 轮询结果 | `GET /history/{prompt_id}` | **通用**（Comfy） | 兜底与完成后拉 outputs |
| 下载成片 | `GET /view?filename&subfolder&type` | **通用**（Comfy） | 从 SaveVideo 产物拉取 |
| 中断当前 | `POST /interrupt` | **通用**（Comfy） | 用户停止任务时调用 |
| 队列读写 | `GET/POST /queue` | **通用**（Comfy） | 见上一节 |

若新模型 **仍是 ComfyUI 托管**：上述行大多可保留，主要换 `workflow_path` + patch 逻辑。  
若新模型是 **独立 HTTP API**（非 Comfy）：整表视为 **替换 API**，需重写 `comfy_client`（建议抽成 `ModelBackend` 接口，jobs 仍调 `run_one_i2v` 语义）。

---

## 5. 工作流与节点语义（Sulphur / MiniMaxH3 专属）

工作流文件：`workflows/sulphur3_webui_video_api.json`。

### 5.1 关键节点（`_patch_workflow` 会改动的）

| 节点 ID | class_type | 运行时写入字段 | 分类 |
|---------|------------|----------------|------|
| `131` | `MiniMaxH3ImageToVideo` | `prompt`, `width`, `height`, `length`, `first_frame`, `last_frame` | **改代码**（换模型节点必变） |
| `135` | `LoadImage` | `image`（上传后的文件名） | **改代码** |
| `136` | `ResizeAndPadImage` | `target_width`, `target_height`；有首帧时接到 `first_frame` | **改代码** |
| `137` | `LoadImage`（动态插入） | 尾帧 `last_frame` | **改代码** |
| `129` | `RandomNoise` | `noise_seed` | **可能改代码** |
| `130` | `CreateVideo` | `fps` | **可能改代码** |
| `92` | `SaveVideo` | `filename_prefix` → `video/tp2v` | **可能改代码** |

无首帧（纯文生）时：将 `first_frame=None`，并 `pop` 掉 `135`/`136`，避免 Comfy 校验失败。  
有尾帧时：新建 `137` LoadImage，接到 `131.inputs.last_frame`（依赖 MiniMaxH3 的 last_frame 语义）。

### 5.2 工作流中固定、当前代码不 patch 的部分

UNET / CLIP / VAE / TurboLoRA / Sampler 等权重与采样节点（如 `127`、`128`、`119`、`134`、`sampler`、`124`…）随 Sulphur 权重绑定。换模型时通常 **整份 workflow JSON 替换**，不必逐节点改 Python，除非新工作流仍要动态改这些字段。

---

## 6. 业务能力 ↔ 模型能力映射

| tp2v 能力 | 调用链 | 依赖的模型能力 | 换模型分类 |
|-----------|--------|----------------|------------|
| 批量 I2V | `POST /api/batch` → `jobs._run_video` → `run_one_i2v(image, prompt)` | 图+文 → 视频；需 `first_frame` | **改代码**（工作流/字段） |
| 长视频段生成 | `POST /api/long` → `jobs._run_long` → `run_one_i2v(..., last_image_path=)` | 首帧 + 可选尾帧约束 | **改代码**（无 last_frame 则改续写策略） |
| 纯文生（长视频第 1 段无图） | `run_one_i2v(None, prompt)` | 允许空 `first_frame` | **改代码**（新模型若不支持 T2V） |
| 段间续写 | `media.extract_last_frame`（ffmpeg）→ 下一段首帧 | 本地抽帧，不依赖模型 API | **通用**（本地） |
| 段合并 | `media.concat_videos` | 本地 ffmpeg | **通用**（本地） |
| 停止任务 | `jobs.stop` → `interrupt_comfy` | Comfy interrupt | **替换 API**（若非 Comfy） |
| 任务断点续跑 | `existing_prompt_id` + `/history` / queue | Comfy prompt_id 生命周期 | **替换 API** / **改代码** |

稳定对外语义建议保持：

```text
run_one_i2v(
  image_path | None,      # 首帧；None = 纯提示词
  prompt: str,
  out_mp4: Path,
  last_image_path | None,  # 可选尾帧
  on_progress, cancel_event, on_prompt_id, existing_prompt_id
) -> Path
```

---

## 7. 与模型强相关、易漏改的代码点

| 位置 | 内容 | 分类 |
|------|------|------|
| `app/comfy_client.py` → `_patch_workflow` | 写死节点 `"131"/"135"/"136"/"137"/"129"/"130"/"92"` 及 `first_frame`/`last_frame` | **改代码** |
| `app/comfy_client.py` → `_summarize_queue_item` | 队列摘要读节点 `131`、`92` | **改代码** |
| `app/media.py` → `get_comfyui_video_length` | `round(s*fps/8)*8+1`（MiniMax/H3 常见帧约束） | **改代码** |
| `app/media.py` → `VIDEO_SIZE_ALLOWED` | 仅 `864x480` / `480x864` / `640x640` | **可能改代码** |
| `app/sulphur_ctl.py` + 路由 `/api/sulphur/*` | 命名与脚本路径绑定 Sulphur | **替换 API**（建议泛化为 `/api/model/*`） |
| `static/index.html` / `app.js` | UI 文案 “Sulphur”、健康/队列面板 | **可能改代码**（展示与路由名） |
| `workflows/*.json` | 整图工作流 | **替换 API**（换文件 + 配置） |

相对 **不必** 为换模型而改的部分（只要后端仍能产出 mp4）：

- 上传、任务状态机、收藏/归档、批量/长视频编排（除 last_frame 策略外）
- ffmpeg 抽末帧与拼接
- tp2v 自身 `service.sh` / 端口 `12006`

---

## 8. 换模型适配清单（建议顺序）

### 情形 A：新模型仍跑在 ComfyUI 上

1. **替换 API**：准备新 `workflow_path`，改 `config.json` 的 `comfy_url` / `workflow_path` / 启停脚本路径。  
2. **改代码**：按新工作流节点 ID/字段重写 `_patch_workflow`（prompt、宽高、帧数、首尾帧、seed、fps、输出前缀）。  
3. **改代码**：同步 `_summarize_queue_item` 的节点 ID。  
4. **改代码**：核对 `get_comfyui_video_length` 与分辨率白名单是否符合新模型。  
5. 确认仍支持：无首帧 T2V、可选 `last_frame`；若不支持，改 `jobs._run_long` 续写逻辑。  
6. 冒烟：批量一张图、长视频 2 段（有/无尾帧）、停止任务、队列 clear。

### 情形 B：新模型是独立 HTTP/gRPC API（非 Comfy）

1. **替换 API**：实现新 backend（上传、提交、进度、下载、取消、健康），替换 `comfy_client` 中生成与队列逻辑。  
2. **替换 API**：`sulphur_ctl` / `/api/sulphur/*` 改为新模型进程管理。  
3. **改代码**：前端健康与队列面板对接新状态结构。  
4. 保持 `run_one_i2v` 或等价接口签名，尽量不改 `jobs.py` 编排。

---

## 9. 接口分类速查

### 通用（Comfy 协议层，同生态可复用）

- `GET /system_stats`
- `POST /api/upload/image`
- `POST /prompt`、`GET /history/{id}`、`GET /view`
- `WS /ws`
- `GET|POST /queue`、`POST /interrupt`

### 必须替换的模型侧 API / 资源

- Sulphur `service.sh` 启停与 `sulphur_service` 配置
- `workflows/sulphur3_webui_video_api.json`（及其中 MiniMaxH3* 节点与权重名）
- 若离开 Comfy：上表「通用」项全部换成新模型 API

### 换模型时大概率要改的代码

- `_patch_workflow`、队列摘要节点 ID
- 帧数公式与分辨率约束
- 首尾帧 / 纯文生是否与新模型能力一致
- 前端 “Sulphur” 文案与 `/api/sulphur/*` 命名（可选清理）

---

## 10. 相关文件索引

| 文件 | 职责 |
|------|------|
| `config.json` / `app/config.py` | 模型 URL、脚本、工作流路径 |
| `app/comfy_client.py` | Comfy 协议 + 工作流 patch + 生成主路径 |
| `app/sulphur_ctl.py` | Sulphur 进程启停/状态 |
| `app/main.py` | 对外 REST 代理 |
| `app/jobs.py` | 批量/长视频编排，调用 `run_one_i2v` |
| `app/media.py` | 时长→帧数、分辨率解析、抽帧、拼接 |
| `workflows/sulphur3_webui_video_api.json` | 当前 Sulphur3 API 工作流 |
| `static/app.js` | 健康状态与 Comfy 队列 UI |

文档版本：与仓库当前 Sulphur3 + MiniMaxH3 工作流实现对齐。换模型落地后请同步更新本节节点 ID 与分类标记。
