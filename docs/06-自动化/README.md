# HiveFlow 自动化规范索引

> 文档状态：Accepted
>
> 责任角色：Director
>
> 本文负责：`docs/06-自动化/` 的目录导航，区分通用 HiveFlow 规则与 HiveOS 本仓本地化配置

本目录是HiveOS现行 **HiveFlow 2.0** 规范的固定版本公开参考副本；唯一权威来源仍为HiveOS的`docs/06-自动化/`，本仓库不作为业务任务读取来源。阅读和运行时的唯一入口是 [HFL-001：规范加载入口](HFL-001-规范加载入口.md)，实际执行由 `scripts/hiveflow/spec_loader.py` 按 [spec-manifest.json](spec-manifest.json) 固定 Git 提交按需加载，不依赖人工记忆。操作权限与事前确认边界统一由仓库根 [AGENTS.md](https://github.com/xiiiblue/hive-os/blob/7cfc29821e67a0427ca321fbc5ce6496cec908a0/AGENTS.md) 决定。

## 1. 通用 HiveFlow 规范（9 份）

以下 9 份规范不含具体项目群名、机器地址或私有配置，供 HiveFlow 通用流程复用：

| 编号 | 文档 | 职责 |
| --- | --- | --- |
| HFL-001 | [HFL-001：规范加载入口](HFL-001-规范加载入口.md) | 三条主路线（`intake`/`review`/`delivery`）、按需阶段包、固定版本加载与失败停止规则 |
| HFL-003 | [HFL-003：协作流程与授权](HFL-003-协作流程与授权.md) | 角色与授权入口、`PR待审`/`完整交付` 两种终点、六步研发流程与 Director 介入时点 |
| HFL-004 | [HFL-004：群反馈处理规则](HFL-004-群反馈处理规则.md) | 群消息受理与拒答、上下文窗口、只读调查边界、查重与 GitHub Issue 登记 |
| HFL-005 | [HFL-005：事项状态与收尾](HFL-005-事项状态与收尾.md) | GitHub Issue 三轴状态、各入口写入边界、与 `REQ`/`BUG` 正式登记的衔接与关单清单 |
| HFL-006 | [HFL-006：研发交付与原群回执](HFL-006-研发交付与原群回执.md) | Hermes 来源关联、PR 待审与最终交付回执、GitHub 交付记录、Markdown 排版与快捷通知脚本 |
| HFL-008 | [HFL-008：工具接入与使用边界](HFL-008-工具接入与使用边界.md) | 工具分工、环境只读排查与部署边界、故障分类、安全隐私与脱敏规则 |
| HFL-009 | [HFL-009：原生自动化任务模板](HFL-009-原生自动化任务模板.md) | 单一调度约定、`adopted_issues` 通用选单、来源证据校验与两类短模板 |
| HFL-021 | [HFL-021：执行占用与接棒](HFL-021-执行占用与接棒.md) | 同仓共享执行占用（`execution_control.py`）与跨会话、跨机器接棒状态机 |
| HFL-016 | [HFL-016：文档维护规则](HFL-016-文档维护规则.md) | 规范→介绍→网站→独立仓维护顺序、离线检查命令、公开边界与验收核对项 |

## 2. HiveOS 本仓本地化与现状（1 份）

| 编号 | 文档 | 职责 |
| --- | --- | --- |
| HFL-022 | [HFL-022：Hermes接入与双机协作](HFL-022-Hermes接入与双机协作.md) | QueenBee/NotifyBee 分工、远程开发机 与 MacMini 双机协作、示例开发环境/示例联调环境 发布公告规则及当前能力状态总表 |

## 3. 配套手册、工具与历史归档

- **给团队看的使用手册**：[自动化手册](../11-手册/05-自动化手册/README.md)（面向成员、评审人和维护者的通俗说明与示例）。
- **本仓自动化脚本与离线测试**：`scripts/hiveflow/`（入口说明见 [scripts/README.md](https://github.com/xiiiblue/hive-os/blob/7cfc29821e67a0427ca321fbc5ce6496cec908a0/scripts/README.md)）。
- **已退出的历史协议与验收流水账**：[HiveFlow 历史归档](https://github.com/xiiiblue/hive-os/blob/7cfc29821e67a0427ca321fbc5ce6496cec908a0/docs/22-历史基线材料/HiveFlow历史归档/README.md)（含旧 Dots/Slack/桥接协议 `HFL-010/011/012/018/019/023` 与 `migration-map.json`，仅作历史核对）。
