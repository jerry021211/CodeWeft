# 多 Agent 目录整理

[文档导航](README.md) · [项目架构](architecture.md) · [当前协作指南](collaboration.md)

本文说明当前模块依赖。末尾的历史验收记录对应当时的版本。

## 当前结构

```text
codeagent/
  tasks/                    原 Task、依赖和执行配置
  multiagent/               原生委派、调度、执行日志、恢复、验证与交付
  runtime/validation.py     共享命令执行、取消和诊断
  worktrees/                共享 Git 快照、路径规则、文件校验
  web/                      Web 宿主和普通会话存储
web/src/features/multiagent/
                            原生执行图、成员详情和状态核对
```

## 清理内容


原生验证不再构造 `CandidateService(None, None)`；改用独立 `ValidationRunner`。
原生文件交付使用 worktrees/files.py。
绑定成员工作目录的方法统一称为 `for_execution_workspace`，不再暗示所有成员属于旧 Team。

## 保留边界

旧 Team 执行包与观察器已退役。数据库升级和历史回退见[操作指南](team-retirement.md)。
没有读取或修改用户运行数据库，没有删除历史任务、Worktree 或生成文件。

## 验证

`tests/test_multiagent_boundaries.py` 约束原生与共享模块不能导入旧 Team，
并在独立 Python 进程中核对实际加载模块。共享命令测试在
`tests/test_validation_runtime.py`，旧数据迁移测试在 `tests/test_retire_teams.py`。

其他回归覆盖原生委派、计划、恢复、普通 Agent、Task、
权限、事件、Web API、缓存前缀、前端组件测试及 TypeScript/Vite 构建。

本次验证记录（2026-10-14，以下分组包含重复用例，不相加作为唯一测试数）：

- 新协作、普通 Agent、Task、Plan Mode、缓存、事件和 Web：195 项通过。
- 新执行与旧 Team 大组：执行 239 项，1 项条件跳过。初跑有一个 LSP 用例因
  沙箱拒绝加载 Anaconda `_ctypes` DLL 失败并产生临时目录清理错误；同一用例
  在正常权限环境复核通过。另一个旧观察器测试误把所有新增表都算作必须观察的表，
  已按原实现的显式允许列表校正覆盖断言，观察器 13 项复核通过。
- 共享验证、模块边界、推理设置和代码智能：35 项在正常权限环境通过。
- 最后复核旧 Team 授权/取消、共享验证和模块边界：27 项通过。
- 前端：120 项通过；TypeScript + Vite 构建通过，保留既有的 bundle 大于 500 kB 提示。
- Python 源码语法检查、`git diff --check` 通过。

未调用付费模型重新运行真实长任务，也未变更用户的运行数据库。
