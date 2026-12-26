# 中育云笔记文字上传器（官方 MDB 模板版）

这个目录用于把 UTF-8 纯文本写入「中育云笔记」原生格式，并可选上传到云笔记服务器。超过 99 页的文本会按整页顺序拆成多个笔记，每个笔记最多 99 页；上传默认放到云端文件夹 `/tool/book` 下。

## 免责声明

- **本脚本仅出于测试 AI 能力而制作，与中育平台等无关**

- **所有程序均由 AI 生成，没有人工核验。我不保证脚本运行符合预期**

- 本脚本接口来源于 [ZhongYuToolbox](https://github.com/Loshop-Studio/ZhongYuToolBox_Next)，遵循 GPL-3.0 license 协议开源。

- 使用前请确认自己有权操作相关笔记，并自行承担删除云端数据带来的风险。

## 工作流程

```text
读取文字
  → 按配置的页面边距自动折行、分页
  → 每个笔记最多取 99 页；超过时按整页拆成多个笔记
  → 复制模板 page_mdb
  → ObjectBox Python SDK 修改每个页面的 MDB：
      TextInfoEntity.content / textSize
      PageEntity.dirName（新 pageId）
      BlackBoardEntity.dir（新版本路径）
      文字图元对应的 CommandInfoEntity GraphAdd.outRect
  → 重写 snapshot.bin：
      保留模板图元 ID、source 文件名
      替换 content、局部 outRect、Paint.textSize
      把文字矩阵平移设为 --margin-left / --margin-top
  → 按该文字坐标和字号生成 screenshot.png
  → 输出完整原生目录
  → 可选上传（默认目标 /tool/book）：
      未提供 token 时：POST TokenAuth/Login 获取 token
      遇到 HTTP 401：用账号密码重新登录一次并重试当前请求
      GET Notes/GetAll（仅解析文件夹路径时）
      OSS 直传
      Resources/AddOrUpdate
      Notes/AddOrUpdate
```

页面使用新生成的 `pageId`，版本使用毫秒时间戳；原始模板不会被覆盖。

文字默认从页面左上角 `(88, 88)` 开始，顶部、左侧、右侧、底部留白默认均为 88 像素；不再沿用模板里约 `(331.6, 221.9)` 的文字偏移。如果还需要更贴近左上角，可以继续调小：

```powershell
--margin-left 32 --margin-top 32
```

四个边距可分别通过 `--margin-left`、`--margin-top`、`--margin-right`、`--margin-bottom` 调整。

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

### 2. 确认后上传

上传支持两种认证方式。认证信息可来自命令行参数、`.env` 文件或环境变量，优先级为：

```text
命令行参数 > .env > 环境变量
```

每个字段独立按该优先级取值。`.env` 的查找顺序是：先读**当前工作目录**的 `.env`；如果不存在，再读**脚本所在目录**的 `.env`。可以这样填写：

```dotenv
# 推荐使用与脚本环境变量一致的键名
ZY_USERNAME=<中育用户名>
ZY_PASSWORD=<中育密码>
ZY_TOKEN=<token 本身，不带 Bearer>
ZY_USER_ID=<user-id>
```

`.env` 也兼容 `username`、`password`、`token`、`userid`（以及 `user_id`、`user-id`）等键名；环境变量仍只使用原有的 `ZY_*` 名称，避免与系统的 `USERNAME` 等变量冲突。`KEY=VALUE` 两侧可有空格，值可以用单/双引号包裹；支持以 `#` 开头的整行注释、行尾注释和 `export KEY=VALUE` 写法，不做环境变量展开。值中包含空白、`#` 或引号时建议使用引号。格式错误的行会在 stderr 给出警告并忽略。空值视为未填写，会继续回退到环境变量。命令行参数（包括显式的 `--token-file`）始终优先于 `.env`。

当前 `.env` 只用于读取上述认证字段；`ZY_API_BASE`、`ZY_PARENT_ID` 等仍只从环境变量读取。

#### 方式 A：直接使用 token

准备一个有效 token。只使用 token 时，脚本不会登录，也不会自动刷新 token：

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

只提供 token 时，接口返回 HTTP 401 后无法自动重新获取 token，脚本会直接退出。

#### 方式 B：使用中育账号密码自动登录

`--username` 和 `--password` 必须同时提供。推荐用 `.env` 或环境变量，避免密码出现在命令历史：

```powershell
$env:ZY_USERNAME = "<中育用户名>"
$env:ZY_PASSWORD = "<中育密码>"
python .\upload_txt.py `
  --text-file .\sample.txt `
  --name "文字笔记" `
  --user-id <user-id> `
  --output-dir .\upload_txt_out `
  --execute
```

也可以直接传 `--username <中育用户名> --password <中育密码>`。登录使用 `--base-url` 指向的学校 API，请求体与中育Toolbox一致：

```json
{"userName": "<中育用户名>", "password": "<中育密码>", "clientType": 1}
```

token 取自响应的 `result.accessToken`。只用账号密码登录时，如果登录响应包含 `userId`，可以省略 `--user-id`；否则需要显式传入。没有提供 token 时，脚本会先登录一次；登录失败直接退出。

如果同时提供 token 和账号密码，脚本优先使用 token；当接口返回 HTTP 401 时，会用账号密码重新登录**一次**并重试当前请求。重新登录失败，或重试后仍返回 401，脚本立即退出，不会循环重试；没有提供账号密码时遇到 401 也会直接退出。

新设备登录可能要求短信验证码。本脚本不发送短信，也不支持输入验证码；遇到 `needSmsVerification` 会报错退出，请先在官方客户端完成验证，或改用 `--token`。

`--execute` 是唯一的联网开关。没有它，脚本不会访问服务器，也不会登录。

上传时默认解析云端文件夹 `/tool/book` 作为 `parentId`。如果该文件夹不存在，或同层存在多个同名文件夹，脚本会在上传前报错；也可以直接传 `--parent-id <fileId>` 或设置 `ZY_PARENT_ID` 跳过路径解析。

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

如果文本超过 99 页，会输出多个 `upload_txt_out/<fileId>/` 目录，每个目录对应一个新笔记：

- 每个笔记最多 99 页，按原文的整页顺序拆分；
- 笔记名自动追加 `（1/N）`、`（2/N）`……，只有一个笔记时不加后缀；
- 每个笔记有独立的 `fileId`、`pageIndex`（从 0 重新开始）和 manifest；
- manifest 中的 `chunkIndex` / `chunkCount` 记录分段序号和总分段数；
- 未执行 `--execute` 时，manifest 的 `parentId` 为 `null`，`folderPath` 记录目标路径；执行上传时 `parentId` 会写为实际解析出的文件夹 ID。

拆分后不能使用 `--file-id` 固定所有笔记的 ID；需要固定 ID 时请限制文本不超过 99 页。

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

认证流程：

- 未提供 token 时，先 `POST /api/TokenAuth/Login`，从 `result.accessToken` 取 token；
- 任何 API 请求返回 HTTP 401 时，如果提供了账号密码，就重新调用一次 `TokenAuth/Login` 并重试当前请求；否则退出。

脚本复刻工具箱的上传流程：

1. 未指定 `--parent-id` 时，`GET /CloudNotes/api/Notes/GetAll`，读取并解密目录后解析 `--folder-path`（默认 `/tool/book`）
2. `POST /api/services/app/ObjectStorage/GenerateTokenV2Async`
3. `PUT <OSS 返回的上传地址>`
4. `POST /CloudNotes/api/Resources/AddOrUpdate`
5. `POST /CloudNotes/api/Notes/AddOrUpdate`

资源清单、笔记请求体以及目录接口响应使用 AES-ECB/PKCS7：密钥按当天本地日期生成，请求体为 Base64 密文。

笔记请求字段：

```json
{
  "fileId": "<new-file-id>",
  "fileName": "<笔记名称>",
  "parentId": "<folder-id>",
  "type": 12,
  "fileUrl": "<oss-note-root>/"
}
```

脚本会为每个拆分后的笔记重复执行步骤 2–5；拆分后的笔记按名称中的 `（1/N）` 顺序排列。相邻两个笔记的上传之间默认等待 30 秒，可用 `--waiting-time <seconds>` 调整（0 表示不等待）。

## 主要参数

| 参数                                   | 说明                                        |
| ------------------------------------ | ----------------------------------------- |
| `--text`                             | 直接传文字                                     |
| `--text-file`                        | UTF-8 文字文件；`-` 表示标准输入                     |
| `--name`                             | 笔记名称；省略时使用文件名或“文字笔记”                      |
| `--output-dir`                       | 本地输出目录，默认 `upload_txt_out`                |
| `--user-id`                          | 当前账号的 userId；可用 `.env` 或 `ZY_USER_ID`；token 模式必填，仅账号密码登录时可由响应填充 |
| `--username`                         | 中育用户名；可用 `.env` 或 `ZY_USERNAME`；需与 `--password` 同时提供 |
| `--password`                         | 中育密码；可用 `.env` 或 `ZY_PASSWORD`；建议用 `.env` 或环境变量，避免出现在命令行 |
| `--folder-path`                      | 上传目标文件夹路径，默认 `/tool/book`                  |
| `--parent-id`                        | 直接指定目标文件夹 fileId；不填则解析 `--folder-path`   |
| `--base-url`                         | 登录和 API 根地址，默认使用学校 API 兜底地址，也可用 `ZY_API_BASE` |
| `--token`                            | token 本身；可用 `.env` 或 `ZY_TOKEN`；可和账号密码同时提供 |
| `--token-file`                       | 从文件读取 token                               |
| `--execute`                          | 真正发送网络请求                                  |
| `--overwrite`                        | 覆盖已存在的本地 `fileId` 目录                      |
| `--file-id`                          | 固定新笔记 fileId；会拆成多个笔记时不能使用                  |
| `--version-base`                     | 版本目录起始毫秒时间戳                               |
| `--font-size`                        | 覆盖模板字号                                    |
| `--margin-left` / `--margin-top`     | 文字区域左侧/顶部留白，默认各 88 像素                     |
| `--margin-right` / `--margin-bottom` | 文字区域右侧/底部留白，默认各 88 像素                     |
| `--line-height-ratio`                | 行高相对字号倍数                                  |
| `--screenshot-font`                  | 截图字体 TTF/TTC；也可用 `UPLOAD_TXT_FONT`        |
| `--aes-date`                         | 覆盖 AES 日期，格式 `YYYY-MM-DD`                 |
| `--timeout`                          | HTTP 超时秒数                                 |
| `--waiting-time`                     | 多个笔记依次上传时的间隔秒数，默认 30；0 表示不等待            |

## 安全与行为约定

- 默认只写本地文件，不访问网络。
- 只有 `--execute` 才发送 HTTP 请求；未提供 token 时会先调用一次 `TokenAuth/Login`，解析文件夹路径时再调用一次只读的 `Notes/GetAll`。
- token 和密码不写入 manifest、结果文件或脚本；请妥善保护 `.env`，不要提交或分享真实凭据。
- 上传成功后会写 `.upload_txt_result.json`，包含 `fileId`、`fileUrl`、资源数、分段序号和实际 `parentId`，不包含 token。
- 脚本不调用 `RefreshToken`；token 失效（HTTP 401）时直接重新调用 `TokenAuth/Login`，且每次 401 最多重新登录一次并重试当前请求。重新登录失败或重试后仍为 401 时退出。
- 脚本不会创建文件夹；`/tool/book` 或同名路径必须已经在云笔记中存在。
- 脚本不会删除、移动或回收任何云端笔记。
- 脚本不会调用工具箱图片上传后的 `RecordPicturesAsync` 旁路报备接口；只调用资源清单和笔记注册所必需的接口。
- 多个拆分笔记依次上传时，默认在相邻两次上传之间等待 30 秒；可用 `--waiting-time` 调整，但不会在最后一个笔记之后额外等待。
- 除 token 失效时的一次重新登录和当前请求重试外，默认不重试。服务器限流时请手动等待后再执行，不要连续重试。

## 当前版本的限制

1. **强绑定这份模板和当前客户端 schema**  
   脚本内置了模板 MDB 使用的 ObjectBox 实体/属性 ID：`TextInfoEntity`、`PageEntity`、`BlackBoardEntity`、`CommandInfoEntity`。不要直接替换或修改 `note91_template/native`；如需换模板，应整套替换四个文件并重新验证。

2. **只处理一个文字图元的模板**  
   当前模板只有 1 个文字图元和 1 个 `TextInfoEntity`。脚本会检查这两个前提，不满足时直接报错，避免静默生成损坏笔记。

3. **没有在服务端做真实上传回归**  
   当前仓库版本的离线验证包括：重新打开生成的 MDB、核对文本/页面 ID/黑板目录、核对 snapshot 文本和 GraphAdd 矩形、检查资源清单、多页生成、超过 99 页时的分块与文本连续性、模拟网络下的 `/tool/book` 路径解析和上传 `parentId`，以及模拟登录、401 重新登录、失败退出和命令行参数 > `.env` > 环境变量的认证配置优先级；生成结果也核对了 snapshot 文字矩阵平移、局部矩形和 screenshot 中的文字位置。最终官方客户端是否正常打开，仍建议用短文本手动上传验证，确认后再批量使用。

4. **分块是独立笔记**  
   超过 99 页时，每个分段都是独立的云笔记文件，名称自动追加 `（1/N）`、`（2/N）`……；脚本不会在服务端做跨文件合并或追加。

5. **不处理新设备短信验证**  
   账号密码登录需要短信验证码时，脚本无法继续，会报错退出。请先在官方客户端完成新设备验证，或改用 `--token`。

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

### 执行 `--execute` 提示缺少 token/登录信息

可以通过命令行参数、`.env` 或环境变量提供。环境变量示例：

```powershell
$env:ZY_TOKEN = "<token>"
```

```powershell
$env:ZY_USERNAME = "<中育用户名>"
$env:ZY_PASSWORD = "<中育密码>"
```

也可以把凭据写入当前工作目录或脚本目录的 `.env`。

### `.env` 没有生效

- 确认文件名为 `.env`，且位于当前工作目录或脚本所在目录。
- 确认键名是 `ZY_USERNAME`、`ZY_PASSWORD`、`ZY_TOKEN`、`ZY_USER_ID`，或受支持的别名。
- 检查是否有更高优先级的命令行参数覆盖了 `.env` 值；环境变量不会覆盖 `.env`。
- `.env` 中留空的值会被当作未填写，并回退到环境变量。

### token 失效后怎么处理

- 同时提供了 `--username`/`--password`：脚本会用账号密码重新登录一次并重试当前请求；重新登录失败会直接退出。
- 只提供了 `--token`：脚本无法重新获取 token，会提示失效后退出，请重新获取 token。
- 新设备登录需要短信验证时无法自动继续，请先在官方客户端完成验证。

### 提示找不到文件夹 `/tool/book`

脚本只解析已有目录，不会自动创建文件夹。请先在云笔记中创建 `tool` 文件夹，再在其中创建 `book` 文件夹；也可以改用 `--parent-id <已有文件夹fileId>` 直接指定目标。

### 生成成功但云笔记列表里看不到

1. 手动刷新云笔记列表；
2. 确认登录账号与 `--user-id` 一致；
3. 确认目标文件夹是 `/tool/book`（或显式指定的 `--parent-id`）；超过 99 页时笔记名会带 `（1/N）` 后缀；
4. 检查 `.upload_txt_result.json` 是否生成以及 `fileUrl` 是否正确。

### 上传失败后想重试

脚本不会自动重试，也不会回滚已经上传到 OSS 但尚未登记的资源。拆分上传时，失败前已经完成的笔记或资源也不会自动撤销。请手动检查失败位置，避免重复创建大量孤立资源。
