# Foxhole 聊天翻译（OCR 版）

把 Foxhole 聊天框里的外语消息实时翻译成中文，显示在一个置顶小窗里。

**不碰游戏**：只截取屏幕上聊天框那一块做文字识别。不注入、不读内存、不改游戏文件、不向游戏发送按键。

> Fan project, not affiliated with Siege Camp. "Foxhole" is a trademark of Siege Camp.

## 功能

- RapidOCR（PaddleOCR 模型）识别聊天框，中英文都认；认过的行会缓存，通常只识别新行
- 用 DeepSeek（或任何 OpenAI 兼容接口）翻译，同一局放在一个对话里，人名地名前后一致
- 地名不翻译，保留英文并加注释：`Old Jack Tar（Endless Shore 西·遗迹基地）`（数据来自官方 War API）
- 术语表：车辆中文叫法、常见俚语（bmats、shirts、QRF…），可自己改 `glossary.txt`
- 官方译名：从你自己的游戏文件里提取官方中英文对照（见下）
- 去重：同一条消息只翻一次；同一人 2 分钟内重复的话、单字符消息（F）不翻
- 只在 Foxhole 窗口在前台时工作
- 接口拒绝翻译的消息（敏感内容）显示「原文（无法翻译）」

## 安装

1. 安装 Python 3.10+（勾选 Add to PATH）
2. 双击 `安装依赖.bat`
3. （可选）生成官方译名表：`python build_official_terms.py`
4. 双击 `启动.bat`，在弹窗里粘贴**你自己的** API key（只保存在本机 `config.json`，已被 `.gitignore` 排除）
5. 游戏用 **无边框窗口（Borderless）** 模式，按 **Ctrl+Alt+S** 框选聊天框

| 快捷键 | 作用 |
|---|---|
| Ctrl+Alt+S | 框选聊天框 |
| Ctrl+Shift+F10 | 暂停 / 继续 |

详细设置见 [使用说明.md](使用说明.md)。

## 文件

| 文件 | 说明 |
|---|---|
| `translator.py` | 主程序 |
| `glossary.txt` | 术语表（英文 = 中文叫法） |
| `map_places.tsv` | 地名表，`python build_map_data.py` 可从官方 War API 重新生成 |
| `build_official_terms.py` | 从本机游戏 pak 提取官方中英对照（只读）。生成的文件属于 Siege Camp，不随项目分发 |
| `config.json` | 首次运行生成，含 API key，**不要分享** |

## 隐私与费用

- 识别出的聊天文字会发送给你配置的翻译服务（默认 DeepSeek）
- 默认 `deepseek-flash`、关闭思考模式，实测每次翻译约 0.0001 美元

## 风险说明

本工具只读屏幕像素，和截图/直播软件同类。但任何第三方工具都没有官方许可保证，使用后果自负。
