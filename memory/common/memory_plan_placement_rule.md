# Memory 放置与命名规则

适用范围：`alpha_lite/memory/` 下所有长期 memory 文档。

## 内容规则

- memory 文档必须使用中文编写。
- memory 只记录需要跨会话保留的规则、标准、接口约定、流程和重要决策。
- 不要把临时调试记录、一次性命令输出、密钥值或完整实施流水账写入 memory。

## Plan 放置规则

- 所有 plan 文档只能放在 `memory/plans/`。
- `memory/provider/`、`memory/portfolio/`、`memory/common/` 等目录不放 plan。
- 如果某份文档的主要作用是“分阶段要做什么、按什么顺序做”，它就是 plan，应移动到 `memory/plans/`。
- 如果某份文档的主要作用是“当前接口支持度、字段来源、标准规则、流程约定”，它不是 plan，应保留在对应领域目录。

## 命名规则

- 只有 `memory/plans/` 下的 plan 文件名可以使用日期开头，格式为 `YYYY-MM-DD_内容概括.md`。
- 除 `memory/plans/` 外，其他 memory 文件名不能以日期开头。
- 非 plan 文件名应直接表达文档主题，使用简短明确的英文小写加下划线命名。
- 示例：`memory_plan_placement_rule.md`、`adapter_standard.md`、`trade_ledger_standard.md`。

## 维护约定

- 共享性的 memory 规则放在 `memory/common/`，不要塞进具体领域目录。
- repo 级 memory 只保留简短持久事实，不保存完整实施计划副本。
- 更新、新增或删除 memory 文件后，同步维护 `memory/index.md`。