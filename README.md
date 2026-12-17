# TP2V（Text / Picture to Video）

基于 Sulphur3（ComfyUI `:8188`）的批量 I2V 与链式长视频工具。Home Board Applications 子应用，端口 **12006**。

## 依赖

- Python 3.10+
- `ffmpeg`（抽末帧、拼接）
- Board 上已启动 **Sulphur3**（ComfyUI `http://127.0.0.1:8188`）— 本应用不代启

## 启停

```bash
cd ~/workdir/workboard/tp2v
./service.sh start|stop|status|restart
# 或前台：./run.sh
```

浏览器：`http://<主机>:12006`

## 功能

1. **批量生成**：多图 + 提示词 → 每张图一个视频任务，成片 `{原图名}.mp4`
2. **长视频**：视频数量 N → N 份提示词 + 可选多帧图 → `seq1…seqN.mp4` → 合并为 `{原图名}_long.mp4`
   - 帧序号：`0` = 第 1 段首帧；`k`（1…N）= 第 k 段尾帧；未填的尾帧由提示词生成
   - 第 1 段无首帧时走 Sulphur 无首帧（纯文生）；后续段无首帧则用上一段尾帧（用户图或抽末帧）续写
   - 每段均可选首尾帧传给 Sulphur（非强制）

提示词可写时长/分辨率（如 `15s`、`864x480`、竖屏）；未写则默认 15s / 864×480。
