# data-recovery（手机数据恢复工具 · 开源重写版）

一个零第三方依赖的 Python 数据恢复工具，只用标准库，处理你**自己设备**上的数据。

![运行效果](docs/assets/demo.png)

📖 详细使用说明（含各手机品牌数据获取方法）：[docs/使用说明.md](docs/使用说明.md)

> 背景：原版软件源码已丢失，本仓库是按原功能（聊天恢复、好友找回、扣扣恢复、
> 视频找回、照片恢复、通话记录、通讯录、文件找回）重新实现的新代码，
> 不是原源码。原版加壳 exe 及 adb、ffmpeg、各品牌 apk 等第三方工具**不在本仓库内**，
> 需要时请从各官方渠道自行下载。

## 功能与真实能力边界

| 功能 | MVP 状态 | 能力边界（不夸大） |
|---|---|---|
| 聊天恢复 | ✅ `chat` | 通用表扫描导出全部现存行（CSV+HTML）；**记录级已删除恢复**：解析未分配空间/freeblock（表结构重构）/freelist 空闲页/WAL 旧页中的残留记录，带字段导出并标注来源与置信度，freeblock 重构的 rowid 通常丢失；恢复不到的残留再用原始字节文本扫描兜底；`secure_delete=ON` 或 VACUUM 后残留通常已清零 |
| 电脑微信明文库 | ✅ `wechat` | 解密后的 contact/message 库专用解析：联系人/聊天记录导出，现存与已删除恢复行合并标注；结构不匹配回退通用导出；zstd 压缩消息需环境自带解压能力 |
| 扣扣恢复 | ✅ 同 `chat` | 同上，适用于未加密的 QQ 本地库 |
| 好友找回 | ⚠️ 部分 | 现存好友随 `chat`/`wechat` 导出；已删除好友可从记录级恢复结果（带字段）或疑似已删除文本里辨认，残留被覆盖则找不回 |
| 通讯录 | ✅ `contacts` | 识别常见 contacts 表结构导出 vCard；结构不匹配时回退通用 CSV 导出，不丢数据 |
| 通话记录 | ✅ `calllog` | 识别常见 calllog 表结构导出 CSV；不匹配时通用导出 |
| 照片恢复 | ✅ `carve` | JPEG/PNG 文件头 carving；碎片化、被覆盖、加密文件恢复不了 |
| 视频找回 | ✅ `carve` | MP4 按 box 结构截取；截断的视频可能无法播放 |
| 文件找回 | ✅ `carve` | PDF/ZIP 签名 carving；同上限制 |

加密数据库（如微信 `EnMicroMsg.db` 的 SQLCipher 加密）**无法直接打开**，
本工具不做破解；请先用合法方式（自己的设备、自己的账号）解密后再导入。

## 用法

需要 Python 3.10+，无第三方依赖。

```bash
# 直接运行（免安装）
PYTHONPATH=src python3 -m data_recovery chat /path/to/decrypted.db -o output/chat
PYTHONPATH=src python3 -m data_recovery wechat /path/to/contact.db -o output/wechat
PYTHONPATH=src python3 -m data_recovery contacts /path/to/contacts.db -o output/contacts
PYTHONPATH=src python3 -m data_recovery calllog /path/to/calllog.db -o output/calllog
PYTHONPATH=src python3 -m data_recovery carve /path/to/backup-or-image -o output/carved

# 或安装后使用
pip install .
data-recovery chat /path/to/decrypted.db
```

每个命令输出 JSON 报告（表名/行数、恢复数量、输出文件清单）。

- `chat` 输出：每张表一个 CSV、`recovered_records_<表名>.csv` 已删除记录恢复、`index.html` 汇总、`suspected_deleted_texts.txt` 疑似已删除文本（兜底）
- `wechat` 输出：`wechat_contacts.csv` / `wechat_messages.csv`（现存与已删除恢复行合并，`_status` 区分）
- `contacts` 输出：`contacts.vcf`（或通用 CSV）
- `calllog` 输出：`calllog.csv`（或通用 CSV）
- `carve` 输出：`recovered_0001.jpg` 等恢复文件 + 报告（来源、偏移、大小）

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试构造了含已删除行的 SQLite 库（未分配空间/freeblock 重构/freelist/WAL
四种残留形态）、仿真电脑微信 contact/message 明文库与含嵌入
JPEG/PNG/MP4/ZIP/PDF 的二进制文件，验证记录级恢复带字段且标注来源与
置信度、现存行不误报、secure_delete 后恢复为空、carving 结果正确。

## 路线图

### v0.2：SQLite 记录级已删除恢复 ✅ 已完成

- [x] 解析 WAL 文件与空闲页/freelist、未分配空间中的完整记录（cell 解析）
- [x] freeblock 中记录头被覆盖的记录按表结构重构（rowid 通常丢失）
- [x] 带字段对应的已删除记录还原，每条标注来源
  （未分配空间 / freeblock / freelist / WAL）与置信度（高/中/低）
- [x] 电脑微信明文库（contact/message）专用解析，含已删除联系人/消息
- 只处理未加密数据库，不涉及任何加密库解密

### v0.3：厂商备份包适配与 QQ 专用解析

- 华为/小米/OPPO/vivo 备份包结构适配：仅解析未加密部分，加密备份不破解
- QQ 数据库表结构专用解析（好友、群聊、消息表字段映射）

### v0.4：图形界面与打包发布

- 图形界面：拖拽导入、一键导出
- 打包 Windows exe 并通过 GitHub Release 发布

### 长期

- 更多文件类型 carving：语音（amr/silk）、视频分片合并等
- 多语言 README

### 明确不做

- 不破解微信/QQ 加密数据库（如 `EnMicroMsg.db` 的 SQLCipher 加密、
  电脑微信 `contact.db` 的 WCDB 加密）
- 不绕过任何应用加密：出于 DMCA 与合规原因，本工具只处理用户
  合法取得的未加密数据

## 声明

仅用于恢复你自己设备、自己账号的数据。不得用于未经授权访问他人数据。
恢复结果请人工核对，本工具不保证恢复完整性。

## 许可证

MIT，见 [LICENSE](LICENSE)。
