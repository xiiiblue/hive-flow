# `docs/06-自动化/` 维护与运行规则

> 文档状态：Accepted
>
> 责任角色：Director
>
> 本文负责：约束 `docs/06-自动化/` 的规范加载底线、目录分工与文档维护检查

本文件在进入 `delivery` 路线或修改 `docs/06-自动化/` 时生效，权限底线服从仓库根 [AGENTS.md](https://github.com/xiiiblue/hive-os/blob/e2efea802d0c06c68ed566dc5e8527bcae6ea895/AGENTS.md)。

## 1. 运行加载底线

- 所有业务任务先通过 `scripts/hiveflow/spec_loader.py` 按固定 Git 提交加载最小规范集，再执行判断；不得凭旧记忆、猜测或从旧仓库外链读取规则。
- 加载规范本身不授予业务执行权限、部署权限或通知权限；权限始终以当前可信通道授权与根 `AGENTS.md` 为准。
- `spec_loader.py` 加载失败、存在未提交的必读规范改动或版本不一致时必须停止，不得降级为旧缓存或部分规则继续执行。

## 2. 文档维护底线

- 通用 HiveFlow 规则写入 `HFL-001/003/004/005/006/008/009/016/021`；HiveOS 特有的机器分工、企微通道名、环境公告时段与本机接入现状只写入 [HFL-022](HFL-022-Hermes接入与双机协作.md)。
- 严禁在规范、脚本或测试中写入真实密钥、Webhook 地址、内网 IP、本机用户路径或群成员私有 ID。
- 修改规范后必须运行：
  - `TMPDIR=/tmp python3 scripts/hiveflow/check_docs.py`
  - `TMPDIR=/tmp python3 -B scripts/hiveflow/tests/test_spec_loading.py`
  - `TMPDIR=/tmp python3 -m unittest discover -s scripts/hiveflow -p "test_*.py"`
  - `TMPDIR=/tmp pnpm docs:check`（涉及脚本或清单变更时按根 `AGENTS.md` 跑 `TMPDIR=/tmp pnpm verify`）。
- 本目录修改不会自动同步到 `docs/11-手册/05-自动化手册/`、`xiiiblue/flow` 网站或 `xiiiblue/hive-flow` 独立仓；维护顺序见 [HFL-016](HFL-016-文档维护规则.md) 与 [IDX-004](https://github.com/xiiiblue/hive-os/blob/e2efea802d0c06c68ed566dc5e8527bcae6ea895/docs/02-设计/00-索引与追踪/IDX-004-副产物维护链路.md)。
