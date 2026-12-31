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
| 安卓微信备份 | ✅ `wechat-android` | 小米 MIUI/HyperOS `.bak` / Android `.ab` 流式提取（免全量解压）→ 从备份配置提取密钥材料 → SQLCipher/WAL 页级解密 → 已删好友导出（CSV/Markdown），可选朋友圈关键词交叉检索；仅限本人合法备份自救，本地离线 |
| 电脑微信明文库 | ✅ `wechat` | 解密后的 contact/message 库专用解析：联系人/聊天记录导出，现存与已删除恢复行合并标注；结构不匹配回退通用导出；zstd 压缩消息需环境自带解压能力 |
| 扣扣恢复 | ✅ 同 `chat` | 同上，适用于未加密的 QQ 本地库 |
| 好友找回 | ⚠️ 部分 | 现存好友随 `chat`/`wechat` 导出；已删除好友可从记录级恢复结果（带字段）或疑似已删除文本里辨认，残留被覆盖则找不回 |
| 通讯录 | ✅ `contacts` | 识别常见 contacts 表结构导出 vCard；结构不匹配时回退通用 CSV 导出，不丢数据 |
| 通话记录 | ✅ `calllog` | 识别常见 calllog 表结构导出 CSV；不匹配时通用导出 |
| 照片恢复 | ✅ `carve` | JPEG/PNG 文件头 carving；碎片化、被覆盖、加密文件恢复不了 |
| 视频找回 | ✅ `carve` | MP4 按 box 结构截取；截断的视频可能无法播放 |
| 文件找回 | ✅ `carve` | PDF/ZIP 签名 carving；同上限制 |

> **合规定位（v0.3 起）**：本工具仅限本人对自己设备的合法本地备份进行数据自救
> 与文件格式研究，100% 本地离线运行，无任何联网上传逻辑。严禁用于未经授权
> 获取、解密或分析他人设备及隐私数据；使用者须自行承担遵守当地法律法规的责任。
> 安卓微信备份解密基于公开格式规范的净室原创实现，不含第三方闭源二进制或真实用户数据。

## 用法

需要 Python 3.10+，无第三方依赖。

```bash
# 直接运行（免安装）
PYTHONPATH=src python3 -m data_recovery chat /path/to/decrypted.db -o output/chat
PYTHONPATH=src python3 -m data_recovery wechat /path/to/contact.db -o output/wechat
PYTHONPATH=src python3 -m data_recovery wechat-android /path/to/backup.bak -o output/wechat-android
PYTHONPATH=src python3 -m data_recovery contacts /path/to/contacts.db -o output/contacts
PYTHONPATH=src python3 -m data_recovery calllog /path/to/calllog.db -o output/calllog
PYTHONPATH=src python3 -m data_recovery carve /path/to/backup-or-image -o output/carved

# 安卓微信备份大库（GB 级）强烈建议装加速后端（零依赖纯 Python 后端很慢）
pip install ".[fast]"   # cryptography，OpenSSL AES-NI 硬件加速

# 或安装后使用
pip install .
data-recovery chat /path/to/decrypted.db
```

每个命令输出 JSON 报告（表名/行数、恢复数量、输出文件清单）。

## 图形界面（v0.4）

Tkinter 图形界面，零第三方运行时依赖，6 个功能页对应 6 个子命令
（聊天恢复 / 电脑微信 / 安卓微信备份 / 通讯录 / 通话记录 / 文件找回），
点击选择文件、填写参数、一键运行，底部实时显示日志与命令预览。
界面文案与 CLI 一致：仅限本人设备合法备份自救，本地离线运行，
不保证恢复成功率。

```bash
# 源码运行（免安装）
PYTHONPATH=src python3 -m data_recovery.gui

# 或安装后使用
pip install .
data-recovery-gui

# 无界面自检（校验 6 个功能页与子命令集合）
PYTHONPATH=src python3 -m data_recovery.gui --selftest
```

Windows exe：从 GitHub Release 下载 `data-recovery-gui.exe` 双击运行，
无需安装 Python；同一个 exe 也可作 CLI 使用：
`data-recovery-gui.exe --cli contacts <db> -o <outdir>`。
自行打包：在 Windows 仓库根目录运行 `build_exe.bat`
（PyInstaller 仅构建期需要，产物零第三方运行时依赖）。

- `chat` 输出：每张表一个 CSV、`recovered_records_<表名>.csv` 已删除记录恢复、`index.html` 汇总、`suspected_deleted_texts.txt` 疑似已删除文本（兜底）
- `wechat-android` 输出：`deleted_friends.csv` / `deleted_friends.md`（已删好友清单），可选 `moments.md`（朋友圈关键词命中）；临时提取与解密库在输出目录 `work/`（带安全标记），加 `--cleanup-work` 导出后自动删除
- `wechat` 输出：`wechat_contacts.csv` / `wechat_messages.csv`（现存与已删除恢复行合并，`_status` 区分）
- `contacts` 输出：`contacts.vcf`（或通用 CSV）
- `calllog` 输出：`calllog.csv`（或通用 CSV）
- `carve` 输出：`recovered_0001.jpg` 等恢复文件 + 报告（来源、偏移、大小）

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试构造了含已删除行的 SQLite 库、合成 MIUI `.bak`（含合成 SQLCipher 库与加密 WAL、朋友圈库，全部为虚构标识）、（未分配空间/freeblock 重构/freelist/WAL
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

### v0.3：安卓微信本人备份自救 ✅ 已完成

- [x] 小米 MIUI/HyperOS `.bak` 流式提取（66 字节头 + ustar 索引 seek，免全量解压）
- [x] 标准 Android `.ab` 提取（未压缩与 zlib 压缩）
- [x] 从备份配置（`auth_info_key_prefs.xml` / `KeyInfo.bin` 等）提取密钥材料
- [x] SQLCipher 页级解密 + `EnMicroMsg.db-wal` 帧解密与已提交事务回放
- [x] 已删好友检索导出（`rcontact` / `DeletedConversationInfo` / `fake_` 时间锚点、
  `lvbuff` 性别/地区/手机号线索）与朋友圈关键词交叉检索
- [ ] QQ 数据库表结构专用解析（好友、群聊、消息表字段映射）
- [ ] 华为/OPPO/vivo 备份包结构适配

#### v0.3 未实测边界（不夸大）

- iOS 备份提取：仅接口占位，尚未在真实 iTunes/Finder 备份上实测
- 加密型 Android `.ab`（`encryption = AES-256`）：不支持，仅支持未加密备份
- `FTS5IndexMicroMsg_encrypt.db`：独立密钥参数，暂未纳入解密范围
- 多 GB 级真实库的 WAL 事务回放：帧解密已在真实小 WAL 上验证，
  回放已在合成库通过完整性校验，尚待多 GB 真机热备端到端复验
- 零依赖纯 Python AES 后端处理 GB 级库很慢，大库请装 `.[fast]` 加速后端

### v0.4：图形界面与打包发布 ✅ 已完成

- [x] Tkinter 图形界面（零第三方运行时依赖）：聊天恢复 / 电脑微信 /
  安卓微信备份 / 通讯录 / 通话记录 / 文件找回 6 个功能页，
  点击选择文件、参数表单、运行日志、命令预览；以子进程调用现有 CLI，
  不复制核心逻辑、不改 CLI 行为
- [x] Windows exe 打包脚本（`build_exe.bat`，PyInstaller 仅构建期需要），
  exe 通过 GitHub Release 发布；同一个 exe 兼作 CLI（`--cli <子命令>`）
  与无界面自检（`--selftest`）

### 长期

- 更多文件类型 carving：语音（amr/silk）、视频分片合并等
- 多语言 README

### 明确不做

- 不处理他人数据：所有解密/恢复功能仅限本人设备、本人账号的合法备份自救
- 不绕过设备锁屏、账号登录验证等访问控制，不提供抓取他人密钥的手段
- 不打包任何第三方闭源二进制（adb、ffmpeg、各品牌工具等请从官方渠道下载）

## 声明

仅用于恢复你自己设备、自己账号的数据。不得用于未经授权访问他人数据。
恢复结果请人工核对，本工具不保证恢复完整性。

## 许可证

MIT，见 [LICENSE](LICENSE)。
