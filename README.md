# 长幅图纸断电残件补扫

长幅图纸扫到一半断电，扫描机只留下一份**尾部截断的 PNG**。值班员上传残件后，
页面标出**第一条要补扫的行**（行号从 1 起算）；再填写补扫起始行并上传补扫图，
无需重传残件。补扫图通过整图核验、且起始行 / 宽度 / 行数全部对得上时，才能
下载原尺寸的完整 PNG。

两份输入均为**仅含 IHDR、IDAT、IEND 的非隔行 8 位灰度 PNG**，全程仅使用
Python 标准库。

## 处理规则

### 残件（容忍模式）

- PNG 签名、IHDR 必须完整且 CRC 通过，否则页面说明原因，任务终止。
- **只消费整条到齐且 CRC 通过的块**：IDAT 数据按块顺序送入 zlib，从图首连续
  还原完整像素行；块在数据或 CRC 中途截断时直接停手，未通过完整 CRC 的字节
  一律不使用。
- 从图首能完整还原多少行就保留多少行，页面给出保留行数与第一条补扫行号
  （`保留行数 + 1`）。
- 以下情况页面说明原因，不进入补扫流程：
  - 残件中存在**完整但未通过 CRC 校验的块**（`crc_failed` 等）——不保留任何行；
  - **没有可保留的行**（`no_kept_rows`）；
  - 残件本身已是完整 PNG，**已无缺行**（`no_missing_rows`）。

### 补扫（严格模式，可换图重试）

- 补扫图必须通过整图核验：结构完整、全部块 CRC 通过、zlib 流正常结束、
  扫描行数与 IHDR 声明高度一致。
- 起始行必须等于残件第一条补扫行；宽度必须与残件相同；行数必须恰好等于缺行数。
- 任一条件不满足都会返回中文原因，会话保持在待补扫状态，**换图即可重试，
  残件无需重传**。
- 全部通过后，残件段与补扫段按来源逐字节拼接，重新编码为原尺寸完整 PNG
  （IHDR 宽高与原图一致，统一 filter None），两段像素与各自来源完全一致。

### 原归档接口

`GET /api/archive` 行为保持不变，始终提供上一张归档图（首次启动用
`samples/seed.png` 播种），与补扫流程互不影响、不会被改写。

## 目录结构

```
app/
  png_parser.py   PNG 解析：残件容忍模式、补扫严格模式、五种行反过滤、重新编码
  server.py       标准库 HTTP 服务：会话、残件/补扫上传、合并下载、归档接口
  web/            前端页面（残件上传、起始行填写、补扫重试、完整图下载）
tools/
  generate_samples.py  生成本地演示样图
  unit_check.py        解析器单元自检
  selfcheck.py         对运行中服务的端到端自检
samples/                   演示样图（由生成脚本产出）
run.py                     隔离模式启动入口
Dockerfile / docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

归档图持久化在命名卷 `sheet-data`（容器内 `/data`）。

## 本地直接运行（仅需 Python 3.11+，无第三方依赖）

```bash
python3 -I tools/generate_samples.py        # 生成样图
python3 -I run.py                            # 启动，默认 :8000
```

## 演示步骤

1. 上传 `drawing-truncated.png`：页面显示从图首保留的行数（样例为前 133 行），
   第一条要补扫的是第 134 行。
2. 起始行保持预填的 134，选择 `drawing-rescan.png` 提交：整图核验与
   起始行 / 宽度 / 行数校验通过，出现下载入口。
3. 下载 `completed.png`：尺寸为原尺寸 120×260，像素与 `drawing.png` 逐字节一致。
4. 故意把起始行改成其他值，或上传宽度 / 行数不符的图：页面说明失败原因，
   可换图重试。
5. 上传 `drawing-bad-crc.png`：残件中完整 IDAT 块 CRC 损坏，页面说明原因且
   不保留任何行。
6. 上传 `bad-magic.png`：魔数错误，页面说明没有可保留的行。
7. 直接上传完整的 `drawing.png`：页面提示已无缺行，无需补扫。

## 自检

```bash
# 解析器单元自检（残件保留规则、严格核验、错误路径、重新编码）
python3 -I tools/unit_check.py

# 端到端自检（需先启动服务，默认打 http://127.0.0.1:8000）
python3 -I tools/selfcheck.py
```

端到端自检覆盖：残件保留行与首条补扫行、起始行 / 宽度 / 行数不符拒绝、
补扫图截断拒绝、失败可换图重试、成功合并后原尺寸且两段像素与来源一致、
完整块 CRC 失败 / 魔数错误 / 无保留行 / 无缺行的页面原因、归档接口不受影响、
会话重置。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 补扫页面 |
| POST | `/api/residual` | 上传残件（multipart 字段 `residual`），返回会话状态与第一条补扫行 |
| GET | `/api/state` | 查询当前会话状态（Cookie 识别，刷新页面不丢任务） |
| POST | `/api/rescan` | 上传补扫图（multipart 字段 `rescan`、`start_row`），失败可重试 |
| GET | `/api/result?download=1` | 下载合并后的原尺寸完整 PNG |
| POST | `/api/reset` | 清空当前会话，开始处理下一张残件 |
| GET | `/api/archive?download=1` | 原归档接口：始终返回上一张归档图 |
| GET | `/api/samples/<name>` | 本地演示样图 |
