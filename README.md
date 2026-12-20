# 中育云笔记文字上传器（官方 MDB 模板版）

这个目录用于把 UTF-8 纯文本写入「中育云笔记」原生格式，并可选上传到云笔记服务器。

## 免责声明

- **本脚本仅出于测试 AI 能力而制作，与中育平台等无关**

- **所有程序均由 AI 生成，没有人工核验。我不保证脚本运行符合预期**

- 本脚本接口来源于 [ZhongYuToolbox](https://github.com/Loshop-Studio/ZhongYuToolBox_Next)，遵循 GPL-3.0 license 协议开源。

- 使用前请确认自己有权操作相关笔记，并自行承担删除云端数据带来的风险。

## 工作流程

```text
读取文字
  → 按模板页面大小自动折行、分页
  → 复制模板 page_mdb
  → ObjectBox Python SDK 修改每个页面的 MDB：
      TextInfoEntity.content / textSize
      PageEntity.dirName（新 pageId）
      BlackBoardEntity.dir（新版本路径）
      文字图元对应的 CommandInfoEntity GraphAdd.outRect
  → 重写 snapshot.bin：
      保留模板图元 ID、source 文件名、矩阵
      替换 content、局部 outRect、Paint.textSize
  → 按模板字号/位置生成 screenshot.png
  → 输出完整原生目录
  → 可选上传：
      OSS 直传
      Resources/AddOrUpdate
      Notes/AddOrUpdate
```

页面使用新生成的 `pageId`，版本使用毫秒时间戳；原始模板不会被覆盖。

## 安装依赖

需要 Python 3.10+。

```powershell
python -m pip install objectbox==5.0.0
python -m pip install pillow
```

- `objectbox==5.0.0`：读取和修改模板 `page_mdb/data.mdb`，必需。
- `pillow`：把文字画进 `screenshot.png`，强烈建议安装。未安装时截图会退化成白底 PNG，但 MDB/snapshot 仍会生成。

不需要 Dart/Flutter。

## 使用

### 1. 只生成，不联网

先检查生成结果：

```powershell
python .\upload_txt.py `
  --text-file .\sample.txt `
  --name "文字笔记" `
  --user-id <user-id> `
  --output-dir .\upload_txt_out
```

命令输出会显示生成的 `fileId`、页数和版本目录。

准备模式不会发送任何 HTTP 请求，也不会要求 token。

### 2. 确认后手动上传

准备一个有效 token。脚本不做登录，也不会自动刷新 token：

```powershell
$env:ZY_TOKEN = "<只填 token 本身，不要带 Bearer>"
```

然后显式执行：

```powershell
python .\upload_txt.py `
  --text-file .\sample.txt `
  --name "文字笔记" `
  --user-id <user-id> `
  --output-dir .\upload_txt_out `
  --execute
```

`--execute` 是唯一的联网开关。没有它，脚本不会访问服务器。

## 生成目录

每页生成一个版本目录，包含官方 MDB 布局：

```text
upload_txt_out/<fileId>/
  .cloud_note_resource_index.json
  .upload_txt_manifest.json
  <version>/
    <pageId>/
      screenshot.png
      snapshot.bin
    page_mdb/
      data.mdb
      lock.mdb
```

如果文本超过一页，会产生多个 `<version>` 和多个独立 `page_mdb`，`pageIndex` 依次递增。

生成的笔记每个页面对应 4 个上传资源：

| 本地资源                                | 上传到 OSS 的对象名               | resourceType |
| ----------------------------------- | -------------------------- | ------------:|
| `<version>/<pageId>/screenshot.png` | `<version>/screenshot.png` | 2            |
| `<version>/<pageId>/snapshot.bin`   | `<version>/snapshot.bin`   | 1            |
| `<version>/page_mdb/data.mdb`       | `<version>/data.mdb`       | 1            |
| `<version>/page_mdb/lock.mdb`       | `<version>/lock.mdb`       | 1            |

资源 `id` 仍使用官方本地路径，例如：

```text
/storage/emulated/0/Android/data/com.friday.cloudsnote/userNote/<userId>/note/<fileId>/<version>/<pageId>/snapshot.bin
```

服务器资源 URL 由上传结果生成。笔记记录中的 `fileUrl` 会以 `/` 结尾，与官方当前样本一致。

## 上传接口

脚本复刻工具箱的上传流程：

1. `POST /api/services/app/ObjectStorage/GenerateTokenV2Async`
2. `PUT <OSS 返回的上传地址>`
3. `POST /CloudNotes/api/Resources/AddOrUpdate`
4. `POST /CloudNotes/api/Notes/AddOrUpdate`

资源清单和笔记请求体使用 AES-ECB/PKCS7 加密：密钥按当天本地日期生成，请求体为 Base64 密文。

笔记请求字段：

```json
{
  "fileId": "<new-file-id>",
  "fileName": "<笔记名称>",
  "parentId": "0",
  "type": 12,
  "fileUrl": "<oss-note-root>/"
}
```

## 主要参数

| 参数                                   | 说明                                        |
| ------------------------------------ | ----------------------------------------- |
| `--text`                             | 直接传文字                                     |
| `--text-file`                        | UTF-8 文字文件；`-` 表示标准输入                     |
| `--name`                             | 笔记名称；省略时使用文件名或“文字笔记”                      |
| `--output-dir`                       | 本地输出目录，默认 `upload_txt_out`                |
| `--user-id`                          | 当前账号的 userId，也可用 `ZY_USER_ID`             |
| `--parent-id`                        | 目标文件夹 fileId，根目录为 `0`                     |
| `--base-url`                         | API 根地址，默认使用学校 API 兜底地址，也可用 `ZY_API_BASE` |
| `--token`                            | token 本身，也可用 `ZY_TOKEN`；推荐用环境变量           |
| `--token-file`                       | 从文件读取 token                               |
| `--execute`                          | 真正发送网络请求                                  |
| `--overwrite`                        | 覆盖已存在的本地 `fileId` 目录                      |
| `--file-id`                          | 固定新笔记 fileId；否则每次生成新 ID                   |
| `--version-base`                     | 版本目录起始毫秒时间戳                               |
| `--font-size`                        | 覆盖模板字号                                    |
| `--margin-right` / `--margin-bottom` | 文字区域右侧/底部留白                               |
| `--line-height-ratio`                | 行高相对字号倍数                                  |
| `--screenshot-font`                  | 截图字体 TTF/TTC；也可用 `UPLOAD_TXT_FONT`        |
| `--aes-date`                         | 覆盖 AES 日期，格式 `YYYY-MM-DD`                 |
| `--timeout`                          | HTTP 超时秒数                                 |

## 安全与行为约定

- 默认只写本地文件，不访问网络。
- 只有 `--execute` 才发送 HTTP 请求。
- token 不写入 manifest、结果文件或脚本。
- 上传成功后会写 `.upload_txt_result.json`，包含 `fileId`、`fileUrl`、资源数等，不包含 token。
- 脚本不会自动登录，也不会自动刷新 token。
- 脚本不会删除、移动或回收任何云端笔记。
- 脚本不会调用工具箱图片上传后的 `RecordPicturesAsync` 旁路报备接口；只调用资源清单和笔记注册所必需的接口。
- 默认不重试。服务器限流时请手动等待后再执行，不要连续重试。

## 当前版本的限制

1. **强绑定这份模板和当前客户端 schema**  
   脚本内置了模板 MDB 使用的 ObjectBox 实体/属性 ID：`TextInfoEntity`、`PageEntity`、`BlackBoardEntity`、`CommandInfoEntity`。不要直接替换或修改 `note91_template/native`；如需换模板，应整套替换四个文件并重新验证。

2. **只处理一个文字图元的模板**  
   当前模板只有 1 个文字图元和 1 个 `TextInfoEntity`。脚本会检查这两个前提，不满足时直接报错，避免静默生成损坏笔记。

3. **没有在服务端做真实上传回归**  
   当前仓库版本的离线验证包括：重新打开生成的 MDB、核对文本/页面 ID/黑板目录、核对 snapshot 文本和 GraphAdd 矩形、检查资源清单和多页生成。最终官方客户端是否正常打开，仍建议用短文本手动上传验证，确认后再批量使用。

## 常见问题

### 报错“缺少 objectbox 模块”

```powershell
python -m pip install objectbox==5.0.0
```

### 提示找不到模板

确认以下目录存在：

```text
note91_template/native/page_mdb/data.mdb
note91_template/native/snapshot.bin
note91_template/native/screenshot.png
```

也可以检查 `--template-dir` 是否指向 `note91_template/native`。

### 执行 `--execute` 提示缺少 token

设置环境变量后再执行：

```powershell
$env:ZY_TOKEN = "<token>"
```

### 生成成功但云笔记列表里看不到

1. 手动刷新云笔记列表；
2. 确认登录账号与 `--user-id` 一致；
3. 确认 `--parent-id` 是想要查看的文件夹；
4. 检查 `.upload_txt_result.json` 是否生成以及 `fileUrl` 是否正确。

### 上传失败后想重试

脚本不会自动重试，也不会回滚已经上传到 OSS 但尚未登记的资源。请手动检查失败位置，避免重复创建大量孤立资源。
