# Export Import Support

最后更新：2026-06-15

职责：导出和导入课程级 `.atmx` 包，并支持远程 demo course 列表和导入。

```text
输入: course_id 或 .atmx package
输出: export package / imported course / demo course catalog
```

## 文件

```text
exports.py   # 导出预览、manifest、打包
imports.py   # 导入事务、ID 重映射、失败清理
courses.py   # demo course 目录和远程包下载
limits.py    # 导入导出限制
```

## 1. 导出预览

输入：`course_id`, `user_id`, 导出选项

动作：统计表数量、预计包大小和可导出内容。

输出：导出预览 payload。

## 2. 导出课程包

输入：`course_id`, `user_id`, 导出选项

动作：生成 `.atmx` 归档和 manifest。

输出：

```text
course-name-course-id.atmx
manifest.json
```

默认包含：

```text
course metadata
knowledge_unit
knowledge_edge
published knowledge documents
docgen assets not stored in DB
source-file parsed images
```

默认不包含：

```text
原始上传二进制文件
vector embeddings
build locks
临时 _build 文件
derived merged_knowledge_base.md
```

## 3. 导入课程包

输入：`.atmx` 文件、当前用户

动作：校验包、重映射 ID、恢复课程、文件元数据、文档和图谱。

课程文档和资料解析结果中的图片可随课程包恢复。HTML、SVG 等非受支持资产及签名不匹配的图片会跳过，并在导入结果中提示；不能把外部课程包中的可执行内容当作可信文件直接恢复。复用资料库已有文件时不覆盖其资产，缺失图片会提示用户。

旧版 `subject` 课程包可恢复课程、正文、资料、图谱和旧式题目知识点关联；缺失的检索切片按当前分段规则从正文重建。原始历史对话引用无法保证全部还原。解析元数据中的服务令牌不会随新导出包传播，也不会从旧包写入目标资料记录。

关闭学习画像时不导出课程画像和知识点掌握状态。关闭对话时，保留的已确认方案不包含对话摘要；同时关闭学习画像时，还会移除方案中的前置诊断答案和备注。方案和正文仍可能包含用户输入，不能视为完全匿名。

构建任务和锁不随课程迁移：导出不包含课程构建锁，导入也会清除旧包携带的锁。未完成的图谱同步记录作为 `skipped` 历史保存，保留已有图谱和同步指标，不恢复源环境任务。运行状态回退读取历史记录时，只有持有当前有效构建锁的非终态记录才视为正在执行，避免旧包或孤立任务记录永久阻塞训练入口。

输出：新课程 ID 和导入结果。

## 4. Demo Course

输入：远程 demo course 标识

动作：读取公开 catalog，下载 `.atmx`，导入为当前用户课程。

输出：demo course 列表或导入结果。

远程目录：

```text
https://raw.githubusercontent.com/aiteachme/assets/main/demo-courses/
```

## 边界

`export_import` 不重新生成知识文档或图谱；导入后需要的索引/构建任务由对应 workflow 接手。

这是 support 用例，不是 LangGraph lane。
