# DocGen 链路

最后更新：2026-10-22

职责：根据 `confirmed_plan` 生成正式知识文档。

用户明确的数量合同与模式默认密度分开保存：`quantity_constraints` 和互不重叠的 `chapter_end_practice_plan.question_count` 是生成、修补和发布提示的统一依据。明确题数不受默认覆盖计划长度限制，不能因题量较大而填空或回退默认题数。章末测试按每批最多 12 题生成并独立复核，题数同时进入输出 JSON Schema 的 `minItems`/`maxItems`，少题响应使用共享结构化校验反馈修复。当前批次的数量与全章背景合同分开传递，保持所有题组的数量、题型和用途，携带已验收题目避免跨批重复；合并后统一编号、核验总量与题型配额，只发布一个单元测试模块。按章 fan-out 必须传递真实 `total_chapters`，多章时不得把全课程文本中抽取到的单个题量套到当前章。整本字数目标低于各章最低篇幅合计时，保留各章的篇幅要求，并在构建计划记录冲突。

进入 DocGen 表示用户已确认方案并开始正式构建。历史对话中的“先规划、暂不构建”是之前的操作阶段要求，不能变成永久禁止生成正文的内容合同；主题、章数、数量、资料和联网限制继续有效。

超过单批规模的有效章末测试采用结构化逐题修补：模型只返回已有题号及该题内容，程序渲染被修改题并逐字保留其它题，不让模型为修几题重写整份题组。题目上下文按原始 Markdown 提供，避免 JSON 字符串的重复转义干扰数学公式与代码。内容修复从首次调用起使用推理模型，输出前完成复算，仅返回成立的最终讲解，不把试算或自我纠正草稿写入解析；修补后不再启动第二个模型复审。程序继续保证替换位置、完整题数、题型配额、分组顺序与题答协议。

```text
输入: confirmed_plan + shared_inputs + profile + diagnose
输出: KnowledgeDoc + markdown + manifest + graph_sync_status
```

## 主流程

```text
load_context
  -> [prepare_global_seed || lock_titles_for_chapters]
  prepare_global_seed -> generate_cover ------------------------------┐
  [prepare_global_seed + lock_titles_for_chapters] -> confirm_and_seed_backbone
  -> build_document_backbone
  -> [build_chapter_execution_brief × N]
  -> assemble_chapter_tasks
  -> [generate_chapters × N]
  -> enhance_chapters
  -> review_chapters
  -> document_consistency_review
  -> repair_or_route
  [repair_or_route + generate_cover] -> merge_review <----------------┘
  -> sync_locked_titles
  -> prepare_knowledge_graph
  -> publish_document
  -> sync_knowledge_graph
```

## 0. 构建入口

`trigger_docgen_build`

输入：`course_id`, `user_id`, `confirmed_plan_id`

动作：读取 `ConfirmedBuildPlan`；检查文件状态和构建锁；写 docgen `accepted`。

输出：`build_session_id`, background task

`run_docgen_background`

输入：confirmed plan payload, `build_session_id`

动作：标记 `building`；执行 `run_docgen_workflow`；成功写 `completed`，失败写 `failed`。

输出：DocGen final state，可选 KG 同步结果。

失败或取消后保留构建状态与章节预览。构建会保存资料摘要与分配、整本骨架、各章执行简报和完整章节草稿。选择“继续尝试”时，先校验已确认方案、资料和模型配置，再复用输入匹配的完整产物。缓存缺失、损坏或某个步骤的输入已变化时，重新执行该步骤；仍然匹配的章节继续复用。增强、复核、发布和图谱同步从本次结果继续执行。重新构建会清理旧续跑记录。异常退出后的构建锁到期后，页面会显示中断并允许继续。

## 1. `load_context`

输入：`course_id`, `user_id`, `file_ids`, `user_prompt`, `confirmed_plan`, `digest_mode`, `model_override`

动作：校验 confirmed plan；准备 `shared_inputs`；生成 `chapter_assignments`；读取 `diagnose` 和 Profile；生成 `learner_profile_text`。

输出：`shared_inputs`, `raw_chunks`, `chapter_assignments`, `retrieval_policy`, `learner_profile_context`, `learner_profile_text`, `document_context`, `docgen_context`

关键字段：

```text
document_context.diagnose
document_context.diagnose_status
document_context.diagnose_note
document_context.diagnose_brief
document_context.learner_profile_text
```

## 2. `prepare_global_seed`

输入：`docgen_context`, `chapter_assignments`, `shared_inputs`, `learner_profile_text`

动作：从用户确认方案和 `DocGenContext` 直接编译 `intent_core`；复用 Ingest 已解析的 section、摘要和 Planner 的章节合同做资料路由。这里既不重复理解学习意图，也不再调用 LLM 做整份文件摘要；资料的教学解释发生在每章 Writer 中。

输出：`intent_core`, `intent_enhanced`, `file_summaries`, `summary_enhanced`, `user_profile`, `source_affinity_by_chapter`, `high_confidence_evidence_units`

关键字段：

```text
intent_enhanced.learning_goal_text
intent_enhanced.teaching_intent
summary_enhanced.high_confidence_evidence
summary_enhanced.chapter_source_affinity
user_profile.prompt_addendum
```

## 3. `generate_cover`

输入：`course_name`, `intent_enhanced`, `summary_enhanced`

动作：生成可选封面；在 `prepare_global_seed` 完成后即启动，与骨架、章节写作、增强和复核并行，只在 `merge_review` 前汇合；失败不阻断正文。

输出：`cover_artifact`, `cover_markdown`

## 4. `lock_titles_for_chapters`

输入：`chapter_assignments`, `confirmed_plan`, `intent_enhanced`

动作：直接采用用户确认方案中的标题并做格式清洗；不再逐章调用 LLM 改写标题。

输出：`locked_titles`

## 5. `confirm_backbone_seed`

输入：`locked_titles`, `chapter_assignments`, `file_summaries`, `source_affinity_by_chapter`, `high_confidence_evidence_units`

动作：不调 LLM；把 confirmed plan 收成骨架种子。

输出：`chapter_generation_plan_seed`, `chapter_task_seeds`, `chapters_enhanced`, `backbone_research_agenda`

`chapters_enhanced[]`：`chapter_index`, `title`, `objective`, `required_elements`, `retrieval_queries`, `source_slices`, `evidence_ids`

## 6. `build_document_backbone`

输入：`chapter_task_seeds`, `summary_enhanced`, `backbone_research_agenda`

动作：用一次整本结构化 LLM 调用只生成 `DocumentBackbone`，统一跨章术语、符号、关键主张、真实前置关系与易混点。它不再携带全部章节 brief，避免一个长输出把各章准备串成整本瓶颈；模型失败时明确降级为空语义骨架，不用关键词或 required elements 拼造教学语义。

输出：`document_backbone`, `guideline`, `backbone_conflict_warnings`

`guideline`：`writing_rules`, `canonical_glossary`, `dependency_edges`, `notation_rules`, `confusion_checks`, `claim_count`

## 7. `build_chapter_execution_briefs`

输入：`chapter_task_seeds`, `document_backbone`, `summary_enhanced`, `learner_profile_text`

动作：LangGraph `Send` 为每章启动一个独立分支，并行生成该章专属 brief，说明怎样讲、怎样举例、怎样练习、怎样使用资料和检索证据；各分支共享整本骨架但只读取本章 seed 和本章资料。失败时只重试当前章节一次；仍失败时保留用户确认的章节 seed 继续，并在该章显著提示执行计划未能细化、题量等要求需要核对。

输出：各分支写入 reducer 字段 `chapter_execution_brief_items`；fan-in 后由 `assemble_chapter_tasks` 排序并冻结为 `chapter_execution_briefs`

## 8. `assemble_chapter_tasks`

输入：`chapter_execution_briefs`, `chapter_task_seeds`, `summary_enhanced`, `guideline`

动作：生成最终章节任务、资料分配表和写作期 KG 骨架。

输出：`chapter_generation_plan`, `chapter_tasks`, `chapters_enhanced`, `dispatch_table`, `preliminary_kg`

`dispatch_table.items[]`：`chapter_index`, `title`, `source_file_ids`, `source_slices`, `evidence_ids`, `retrieval_queries`, `claim_targets`, `confusion_targets`

`preliminary_kg`：`nodes[]`, `edges[]`。它只含 confirmed chapter 对应的结构 `topic`，不根据 required elements、教学活动、brief 或关键词生成概念/技能/误区节点，也不是最终落库图谱。

## 9. `generate_chapters`

输入：`chapter_task`, `guideline`, `dispatch_table`, `summary_enhanced`, `user_profile`

动作：LangGraph `Send` 按章 fan-out。各章执行简报已生成至多 `docgen.max_retrieval_queries_per_chapter` 条检索词。本地资料检索与有限在线校准并行执行，预选切片、本地结果和在线结果统一筛选、读取、压缩后交给 Writer。Writer 按确认方案生成正文，篇幅或数量偏差由发布检查提示。同一章节分支随后读取全文，由轻量模型分批生成章末题目，再由主模型独立复算答案。复算服务不可用时，通过结构、数量、题型及去重检查的初稿可带提示保留。题组无法使用时保留正文并提示补充章末测试。正文无内容时停止发布并保留可用预览。完整章节草稿另存为续跑记录，预览可能截断。仅当 `docgen.allow_external_search=false`、没有可用在线 retriever 或外部服务失败时不产生在线结果。

输出：`chapter_drafts`, `research_traces`, `claim_ledgers`, `claim_evidence_maps`, `evidence_ledgers`, `conflict_reports`

## 10. `enhance_chapters`

输入：`chapter_drafts`, `intent_profile`, `summary_enhanced`, `preliminary_kg`

动作：增强 Writer 已请求的 Mermaid、静态图、交互 HTML 和练习资产。确定性逻辑解析、校验资产协议和渲染格式。交互页只从正文选取位置和上下文。题答块内可明确归属的块级公式先补齐引用格式，无害的文末分隔线和注释保留。全部增强稿就绪后按发布规则规范化 Markdown，再用整本内容启动一次 KG LLM prefetch。预取或快照失败会记录状态，由发布后的图谱同步补抽。该后台批次遵守 `knowledge_graph.prefetch_concurrency` 局部上限，与按章复核、跨章检查和局部修补并行运行。

输出：`enhanced_chapter_drafts`, `asset_manifests`, `practice_manifests`, `kg_prefetch_status`

## 11. `review_chapters`

输入：`enhanced_chapter_draft`, `guideline`, `dispatch_table`, `chapters_enhanced`, `summary_enhanced`, `user_profile`

动作：按章记录证据、篇幅、Markdown 和章末题答结构问题。标准题答区是唯一且位于章末的 `## 单元测试`，QUESTION/ANSWER 交替，选择题使用 A-D，答案和解析保持在对应题答块内。发现题答格式或篇幅偏差时记录提示，并产出供图谱收口使用的章节主题结构。

输出：`reviewed_chapter_overlay_items`, `chapter_review_report_items`, `review_action_items`, `kg_refinement_items`

## 12. `document_consistency_review`

输入：`reviewed_chapter_overlay_items`, `enhanced_chapter_drafts`, `guideline`, `dispatch_table`

动作：先用规则检查章节数量、重复标题和骨架术语，再用一个局部 LLM 槽做整本结构化复核，聚焦实际的概念、公式、例题和跨章矛盾。模型输出能定位到现有小节的纠错动作。数量和排版由程序记录。复核服务不可用时保留规则结果并记录提示。增强阶段启动的 KG prefetch 同时继续按 section 并行运行。

输出：`reviewed_chapter_drafts`, `document_consistency_report`, `review_decision`, `review_actions`

## 13. `repair_or_route`

输入：`reviewed_chapter_drafts`, `review_actions`, `document_consistency_report`

动作：程序直接修复可确定的 Markdown 排版问题。结构化复核标记的内容错误进入局部修补，紧凑模式同样处理。正文支持原位 `replace_text` 和现有小节 `replace_section`。测试修补依据目标标题路由，大题组纠错按题号替换，其余情况可替换测试模块。修复器直接输出纠错后的内容，程序核对目标范围、题答结构和数量。修补失败时在同一目标内最多尝试三次，已应用的其它修补继续保留。低 evidence binding 保留证据分数和提示。正文实际变化的小节由最终图谱同步按内容哈希补抽。

输出：`reviewed_chapter_drafts`, `repair_trace`, `unresolved_warnings`, `kg_refinement_items`, `kg_prefetch_status`

## 14. `merge_review`

输入：`reviewed_chapter_drafts`, `cover_markdown`

动作：按章节顺序合并整本文档，并提示需要核对的篇幅、数量、题答格式和未定位的复核意见。缺章、空正文或已定位到小节且修补失败的内容错误会暂停发布，并保留章节预览。

输出：`merged_markdown`, `enriched_markdown`, `chapter_metadatas`, `merge_review_report`

## 15. `sync_locked_titles`

输入：`merged_markdown`, `chapter_metadatas`, `locked_titles`

动作：确保最终标题和 `locked_titles` 一致。

输出：`final_chapter_titles`, `title_review_report`, `merged_markdown`, `enriched_markdown`

## 16. `prepare_knowledge_graph`

输入：`chapter_metadatas`, `title_review_report`, `reviewed_chapter_drafts`, `document_backbone`, `preliminary_kg`, `kg_refinement_items`, `build_session_id`

动作：在最终标题同步后读取增强阶段已经启动的整本 KG prefetch；只有缓存缺失才用最终 Markdown 兜底启动一次。该节点立即用当前缓存快照生成 `docgen_kg_draft`，不在发布前固定等待；文档发布与剩余抽取继续并行。质量门只决定当前草稿能否在文档发布后被 fast-finalize 复用，不在此节点写图谱表。

输出：`docgen_kg_draft`, `kg_prefetch_metrics`, `kg_prefetch_ready`, `kg_draft_early_persist_metrics`

质量门会检查章节覆盖、边端点唯一性、关系方向、可考核/画像节点、诊断型节点和结构关系。`kg_draft_early_persist_metrics` 为兼容既有状态结构保留，当前构建固定记录 `deferred_until_document_publish` 且发布前计数为 0。

`KnowledgeUnit`、`KnowledgeEdge`、`KnowledgeGraphSourceRef`、补抽和废弃收口统一由 KnowledgeDoc 发布后的 `sync_knowledge_graph` 完成。因此进程在发布前退出时不会留下本轮 query-visible KG 半成品；`rollback_knowledge_graph` 仅保留旧版 early-persist 状态的兼容清理。

## 17. `publish_document`

输入：`merged_markdown`, `chapter_metadatas`, `intent_enhanced`, `summary_enhanced`, `user_profile`, `chapters_enhanced`, `dispatch_table`, `preliminary_kg`, `docgen_kg_draft`, `kg_draft_early_persist_metrics`, `guideline`

动作：发布 markdown；写 `docgen_manifest`；写 `KnowledgeDoc`；更新课程文档摘要。

输出：`doc_ids`, `built_paths`, `build_group_id`, `merged_path`

## 18. `sync_knowledge_graph`

文档发布后，知识图谱收口与向量索引收口并行执行。向量侧会同时处理用户上传资料和本轮已发布知识文档；即使课程没有上传文件，也会把正式知识文档切成稳定的内部检索源并写入 embedding。课程重建时，正文变化的 chunk 会删除旧向量并重新嵌入，不能因为旧索引表已存在就误判新文档可检索。

资料分块与向量写入在工作线程中分阶段完成，等待 embedding 网络请求时不持有数据库会话或课程索引写锁。写入前会重新校验分块所属任务、正文和 embedding 配置；较旧任务不能覆盖新任务的向量，上传资料的旧快照也不能回写较新的解析正文。课程索引写入在本地按课程串行，云端另用 PostgreSQL 事务 advisory lock 协调进程；向量存储使用独立连接，因此不能在持有 SQLite 写事务时调用向量写入。只有实际向量齐全的资料才标记为 `embedded`；失败、取消或停用时保留可重试的 `chunked` 状态。未变化的分块按批读取并复用向量，避免逐块刷新数据库。

输入：`doc_ids`, `merged_markdown`, `chapter_metadatas`, `docgen_kg_draft`, `build_session_id`

动作：全部章节增强完成后用整本增强稿启动唯一一次 KG 预取，与 review、repair 和文档收口交织运行；无拓扑依赖的 section 并发抽取。正式同步按 section key 与 content hash 复用未变化结果，只对修复或改名后未命中的 section 做 catch-up；消费缓存时会等待有界重试窗口，若仍需取消后台任务，会先确认请求已经退出，避免同一 section 被后台与正式同步重复调用。文档发布后，KG Doc Sync 与课程向量索引检查并行启动：前者正式固化图谱，后者在运行时允许写入但索引缺失时自动补建并复验；仍不可查询则明确失败，避免假成功后伴读长期降级。

输出：`graph_sync_status`, `graph_sync_metrics`, `vector_index_status`, `vector_index_chunk_count`

## Diagnose/Profile 入口

```text
confirmed_plan.diagnose -> diagnose_brief -> learner_profile_text
user.profile_json + course.profile_json -> learner_profile_text -> user_profile.prompt_addendum
```

影响：`chapter_execution_briefs`, `generate_chapters`, `review_chapters`, `document_consistency_review`

## 修改检查

- 新字段进 `state.py`。
- 新 LLM 调用进 `lib/model_policy.py`。
- 批量 LLM 用 `run_llm_tasks(...)`。
- DocGen 不直接写 `KnowledgeUnit/KnowledgeEdge`。
