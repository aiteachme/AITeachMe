# 15. 课程项目导入与导出

**状态**: 已实现（后端，ContentStore 统一，导入安全边界已加固）
**最后更新**: 2026-04-27

---

## 1. 文档目标

本文档定义 AITeachMe 的课程级导入与导出能力：

- 将一个 Course 下的已生成产物打包成单个 `.atmx` 文件。
- 导入后尽量复用已构建内容，直接进入交互、测验、知识文档与图谱浏览。
- 同时覆盖本地部署、未来中心化部署和演示课程分发。

当前实现以现有数据库和 content store 为准，不导出已经移除或尚未恢复的课程结构表。

---

## 2. 导出文件格式

`.atmx` 是一个 ZIP 压缩包，内部使用 JSON 序列化数据库数据，并携带可迁移的课程资产。当前导出器不打包原始上传文件或独立的 raw markdown 文件；解析正文和检索 chunk 通过数据库记录进入导出包，资料图片随解析缓存导出。

```text
course_export.atmx
├── manifest.json
├── db/
│   ├── course.json
│   ├── raw_file.json
│   ├── course_file.json
│   ├── retrieval_chunk.json
│   ├── knowledge_document.json
│   ├── knowledge_unit.json
│   ├── knowledge_edge.json
│   ├── knowledge_graph_sync_run.json
│   ├── knowledge_graph_source_ref.json
│   ├── question_type_registry.json
│   ├── question_template.json
│   ├── exam_paper.json
│   ├── exam_paper_item.json
│   ├── user_knowledge_state.json
│   ├── chat_session.json
│   └── chat_message.json
├── knowledge/
│   └── cover.<ext>              # 可选，当前 DocGen 封面稳定资产
├── share_assets/                # 课程知识文档引用的资产
└── files/assets/                # 资料解析资产，按资料存储段分目录
```

`manifest.json` 读取端必须允许未知字段。新增字段应优先放在 `package`、`tables` 或 `extensions` 下，避免未来扩展时破坏旧包导入。

---

## 3. 当前导出范围

导出入口由 `backend/app/workflows/support/export_import/exports.py` 的 `TABLE_REGISTRY` 驱动。当前包含：

- `course`
- `raw_file`
- `course_file`
- `retrieval_chunk`
- `knowledge_document`
- `knowledge_unit`
- `knowledge_edge`
- `knowledge_graph_sync_run`
- `knowledge_graph_source_ref`
- `question_type_registry`
- `question_template`
- `exam_paper`
- `exam_paper_item`
- `question_knowledge_unit_link`
- `user_knowledge_state`
- `chat_session`
- `chat_message`

知识图谱当前由 `knowledge_unit + knowledge_edge` 表达，并通过 `knowledge_graph_sync_run + knowledge_graph_source_ref` 保留同步批次和章节/源文件溯源。旧设计中的 `knowledge_node` 不再作为导出表名。
Planner 已确认构建方案随 `chat_session.meta_json.confirmed_plan` 导出；关闭对话记录时只保留已确认方案所需的规划信息，不导出消息、对话摘要和未确认草稿。同时关闭学习画像时，还会移除方案中的前置诊断答案和备注，并清空课程画像。方案、资料和知识文档仍可能包含学习目标或其他个人输入，分享前应自行检查。导入器仍兼容读取旧包中的 `db/confirmed_build_plan.json`。资料解析元数据在打包和导入时会移除解析服务令牌。

---

## 4. 不导出的表与数据

以下结构不是当前实现的业务表，因此不会出现在导出包中：

- `curriculum`
- `teaching_unit`
- `taxonomy_anchor`
- `theme_tree_node`
- `unit_dependency`
- `graph_digest_job / curriculum_derive_job / question_build_job / exam_generate_job / exam_grade_job`

以下数据属于运行时、可重建派生数据或不随课程包迁移的数据：

- `chunk_embeddings`
- `mastery_drill_session`、`mastery_drill_attempt` 和 `mastery_drill` 模式的试卷
- `user`
- 原始上传二进制文件
- raw markdown 存储文件
- `.build.lock`
- `build_status.json`
- `_build/`
- `versions/`
- `temp/`
- `debug/`
- `merged_knowledge_base.md`

如果未来恢复课程结构能力，需要同步扩展数据库迁移、导出清单、导入重映射和 API 契约。

---

## 5. 文件资产

当前导出器打包课程展示资产：

- DocGen 发布封面：`knowledge/cover.<ext>`
- 知识文档引用的资产：`share_assets/`。导入时仅恢复满足大小和文件签名检查的 PNG、JPEG、GIF、WebP 图片；HTML、SVG 等其他资产会跳过并返回导入提示，因此图示或交互内容可能无法迁移。
- 资料解析资产：`files/assets/<资料存储段>/`。导入时按目标用户和资料 ID 恢复，并采用相同的图片格式、签名和大小校验。

当前导出器不会打包：

- 原始上传文件：`files/raw_files/...`
- raw markdown 存储文件：`files/raw_markdowns/...`
- 合并后的知识文档 markdown：`merged_knowledge_base.md`
- 构建中间态和历史版本：`_build/`、`versions/`、`temp/`、`debug/`

原因：

- `.atmx` 的 MVP 目标是迁移可学习内容和结构化产物，不是完整文件系统备份。
- 原始资料可能包含隐私、版权或过大的二进制文件。
- 解析正文已经落在 `raw_file.markdown_content`、`retrieval_chunk` 和知识文档相关表中。

导入器兼容读取旧包中的 `files/raw_files`、`files/raw_markdowns` 和旧式 `subject` 资料路径。复用资料库已有文件时不会覆盖其资产；如果已有资料缺少包内图片，会提示用户检查资料库或重新上传。导入时会清理路径型字段和向量字段，在目标环境下重建新的 storage key。

---

## 6. ID 与外键重映射

导入流程需要保证以下依赖顺序：

```text
course
-> raw_file
-> course_file
-> retrieval_chunk
-> knowledge_document
-> knowledge_unit
-> knowledge_edge
-> knowledge_graph_sync_run
-> knowledge_graph_source_ref
-> question_type_registry
-> question_template
-> exam_paper
-> exam_paper_item
-> question_knowledge_unit_link
-> user_knowledge_state
-> chat_session
-> chat_message
```

重点规则：

- `course.id` 导入时始终生成新的 `course_id`，避免覆盖现有课程。
- `raw_file.uid` 会重新生成，避免跨环境唯一约束冲突。
- Planner 已确认计划内联在 `chat_session.meta_json.confirmed_plan`，导入时会重新生成 `confirmed_plan_id`。
- `retrieval_chunk.document_id`、`knowledge_edge.source_node_id / target_node_id`、试题和画像中的 `knowledge_unit_id` 必须按新 ID 重映射。
- `knowledge_graph_source_ref.sync_run_id / knowledge_document_id / entity_id / source_file_ids_json` 必须按导入后的同步记录、知识文档、节点/关系和源文件 ID 重映射。
- 知识点和关系的 `evidence_refs_json` 中的资料、切片 ID 同样需要重映射；缺少来源时跳过引用并提示。
- `chat_session.meta_json.confirmed_plan.selected_file_ids_json` 需要按 `raw_file` 新 ID 重映射。
- 所有 `user_id` 字段映射为导入端当前用户。

---

## 7. API

```text
POST /api/v1/courses/{course}/export/preview
POST /api/v1/courses/{course}/export
POST /api/v1/courses/import
GET  /api/v1/demo-courses
POST /api/v1/demo-courses/{identifier}/import
```

导出请求体：

```json
{
  "include_raw_files": false,
  "include_raw_markdowns": true,
  "include_knowledge_docs": true,
  "include_chat_history": true,
  "include_exam_history": true,
  "include_profile": true
}
```

常见用法：

- 教师分发预构建课程包：通常关闭 `include_chat_history` 和 `include_profile`。
- 设备迁移：按需打开解析缓存、对话、考试与画像；原始上传文件仍需单独备份。
- 只分享构建结果：保持 `include_raw_files=false` 且可关闭 `include_raw_markdowns`。

---

## 8. 导入安全边界

`.atmx` 是外部输入，导入端必须按不可信文件处理。

当前后端边界：

- 只接受 `.atmx` 和兼容 `.zip` 后缀。
- 上传复制过程分块写入临时文件，超过 `MAX_IMPORT_PACKAGE_SIZE_MB` 直接拒绝。
- 解压前校验 archive member 数量和总解压体积。
- 导出包也受同样的文件数量和总大小限制；单张资料或课程图片不能超过 16 MiB。
- 拒绝绝对路径、`../` 和其他会逃出目标目录的 archive path。
- `manifest.json` 缺失、格式不合法、版本不支持时返回业务错误。
- 每个 `db/<table>.json` 必须是 `{ "records": [...] }` 形态。
- 导入必须实际生成且只生成一个 `course`，否则回滚并返回无效课程包错误。
- 导入后 retrieval chunk embedding 会按目标环境 best-effort 重建；向量索引不作为包内强一致资产。
- 旧版 `subject` 包未包含检索切片时，会依据已恢复正文重新切片并调度索引；历史对话中原有的切片引用可能无法完整恢复。

当前错误语义：

| 场景 | HTTP | 错误码 |
| --- | --- | --- |
| 包格式错误、manifest/table 不合法、缺少 course | 422 | `INVALID_IMPORT_PACKAGE` |
| 上传包或解压包超过限制 | 413 | `IMPORT_PACKAGE_TOO_LARGE` |
| 演示课程目录不可用 | 502 | `DEMO_COURSE_CATALOG_UNAVAILABLE` |

---

## 9. 演示课程分发建议

首页“演示课程”统一由后端读取项目公开 assets 仓库目录。前端不要直接硬编码远程路径，而是统一请求后端课程目录接口；公开目录暂不可用时返回空列表，也不影响手动上传 `.atmx` 导入。

推荐在 `aiteachme/assets` 仓库中固定一套公开前缀：

```text
demo-courses/
├── catalog/
│   └── v1/
│       ├── display-order.json
│       └── index.json
├── atmx/
│   └── <course_slug>.atmx
└── covers/
    └── <course_slug>.png
```

运行时职责：

- 后端读取 `https://raw.githubusercontent.com/aiteachme/assets/main/demo-courses/catalog/v1/index.json`。
- assets 仓库生成目录时按 `display-order.json` 的 `packages` 顺序排列课程；未配置的新课程按名称稳定追加，因此无需改前端即可出现。
- 后端读取 catalog 时必须带 no-cache 请求头和一次性 query，避免拿到旧索引。
- 前端只消费统一后的演示课程目录 API，按返回顺序从左到右、逐行展示课程，不维护第二份排序配置。
- 真正导入时，由后端下载到临时目录后复用同一套 `import_course()` 逻辑。
- 后端只允许课程包 URL 位于固定 `aiteachme/assets` 演示课程前缀下。
- 下载时同时检查 catalog 声明大小、HTTP `Content-Length` 和实际流式写入字节数。
- catalog 可提供 `sha256`，后端下载后校验，不匹配则拒绝导入。
- 云端页面导入的是当前云端账号；本地用户如需导入课程包，走上传 `.atmx` 入口。
- 需要离线分发时，运维侧下载 `.atmx` 后通过前端“上传导入”入口导入。

一句话原则：

> 演示课程主源统一为项目公开 assets 仓库；私有 OSS 不参与公开分发，手动 `.atmx` 导入仍复用同一套导入执行器。

---

## 10. 格式演进规则

数据库后续如果有大改，`.atmx` 兼容性按以下原则处理：

- 不破坏旧 reader 的新增信息，优先放入 manifest 的 `extensions` 或新增可选表。
- 表结构字段新增时，优先保持旧字段可为空或可由导入端补默认值。
- 表名、主键语义、外键语义发生破坏性变化时，需要新增导入兼容分支或升级 `format_version`。
- `format_version` 只在旧 reader 无法安全读取时升级；普通新增字段不应随意升级。
- 不把数据库备份语义塞进 `.atmx`。完整环境迁移应走数据库和对象存储备份链路。

---

## 11. MVP 约束

- `KnowledgeUnit` 的 alias、evidence 和轻量 revision 仍保存在 JSON 字段内，导入导出不拆分子表。
- 导入后不自动创建课程结构表。
- 向量索引属于可重建派生数据，不作为跨环境强一致资产处理。
- 原始上传文件不随 `.atmx` 导出；用户需要跨设备迁移原始资料时，应单独备份文件或重新上传。
