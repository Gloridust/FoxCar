# 训练与模型导出

运行在 PC（RTX 3060 12G）上。

## 流程

1. 从 `data/` 读取采集的数据
2. PyTorch 训练
3. 导出 ONNX
4. 用 RKNN-Toolkit2 量化成 int8 并转换为 `.rknn`，输出到 `models/`
5. 部署到开发板

## 模型约束

- 只用普通卷积结构。Rockchip 官方模型库对 RV1106 列出可用的只有 mobilenet 和 yolov5/v10/v11 一类模型，Transformer、分割、CLIP 都不在列表里
- 量化需要一批有代表性的校准图像，从真实采集数据里抽
- 量化后的模型要在板端对比精度，不能只看 PC 上的浮点结果
