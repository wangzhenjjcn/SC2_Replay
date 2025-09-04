# SC2 Replay Parser (Qt6)

本项目提供一个基于 PySide6 (Qt6) 的图形界面工具：
- 遍历指定目录下所有 `.SC2Replay` 文件
- 解析对战信息：对战时间、双方名称、胜负结果、时长、地图名称
- 在表格中显示，并支持导出为 Excel

## 环境准备

1. 安装 Python 3.10+（建议 3.10/3.11）
2. 安装依赖：

```bash
pip install -r requirements.txt
```

> 解析优先使用 `sc2reader`，若部分版本或录像无法解析，将回退至 `s2protocol + mpyq`。

## 运行

```bash
python -m sc2_ui
```

## 打包（可选）
可使用 `pyinstaller` 进行打包：

```bash
pip install pyinstaller
pyinstaller -F -w -n SC2ReplayViewer sc2_ui/__main__.py
```

## 目录结构

- `sc2_ui/` Qt 应用与解析逻辑
- `requirements.txt` 依赖 