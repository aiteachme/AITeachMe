import json
import re

import pytest

from app.shared.infra.exceptions import LLMTimeoutError
from app.workflows.digest.docgen.lib import unit_tests
from app.workflows.digest.docgen.lib.unit_test_generation import generate_chapter_unit_test_markdown
from app.workflows.digest.docgen.lib.presentation_policy import normalize_docgen_presentation
from app.workflows.digest.docgen.lib.publish import _prepare_chapter_markdown, build_merged_markdown
from app.workflows.digest.docgen.lib.unit_tests import (
    ChapterUnitTestItem,
    ChapterUnitTestSet,
    append_unit_test_markdown,
    normalize_published_unit_test_sections,
    render_unit_test_markdown,
    strip_existing_unit_test_sections,
    unit_test_structure_issues,
)


def test_unit_test_contract_requires_non_empty_explanation_steps() -> None:
    markdown = (
        "# 函数\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜填空题｜基础｜考点：函数定义**\n>\n"
        "> **题目**\n>\n> 函数有意义的自变量集合称为 ______。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> 定义域。\n"
    )

    empty = markdown + ">\n> **解析步骤**\n>\n"
    issues = unit_test_structure_issues(markdown)
    empty_issues = unit_test_structure_issues(empty)

    assert any("解析步骤" in issue for issue in issues)
    assert any("解析步骤为空" in issue for issue in empty_issues)


def test_unit_test_contract_accepts_distinct_questions_with_the_same_answer() -> None:
    result = ChapterUnitTestSet(items=[
        ChapterUnitTestItem(
            type="填空题", target=f"相反数求和{value}", stem=f"计算 ${value}+(-{value})$。",
            answer="$0$", basis="互为相反数的两个数相加为零。",
        ) for value in (1, 2)
    ])
    markdown = render_unit_test_markdown(result, title="相反数", min_items=2, fallback_targets=[])

    assert unit_test_structure_issues(markdown, expected_question_count=2) == []


def test_unit_test_contract_rejects_identical_question_answer_pairs() -> None:
    result = ChapterUnitTestSet(items=[ChapterUnitTestItem(
        type="填空题", target="相反数求和", stem="计算 $1+(-1)$。",
        answer="$0$", basis="互为相反数的两个数相加为零。",
    )])
    markdown = render_unit_test_markdown(result, title="相反数", min_items=1, fallback_targets=[])
    pair = markdown[markdown.index("> [!QUESTION]"):]
    duplicated = markdown + "\n" + pair.replace("Q01", "Q02")

    assert any("完全重复的题目" in issue for issue in unit_test_structure_issues(duplicated))


def test_explanation_lines_remove_repeated_full_width_step_numbers() -> None:
    lines = unit_tests._markdown_explanation_lines(
        "（1）（1）先确定定义域；（2）（2）再代入表达式。"
    )

    assert lines == ["先确定定义域", "再代入表达式。"]


def test_explanation_lines_preserve_leading_decimal_value() -> None:
    lines = unit_tests._markdown_explanation_lines("1.5 是代入公式后得到的临界值。")

    assert lines == ["1.5 是代入公式后得到的临界值。"]


@pytest.mark.anyio
async def test_structured_unit_test_generation_uses_full_body_and_publishes_canonical_pairs() -> None:
    body = "# 函数\n\n## 定义与对应关系\n\n" + "完整正文。" * 5000
    captured_body = ""
    call_models: list[str] = []

    async def fake_llm(messages, **kwargs):
        nonlocal captured_body
        captured_body = str(messages[-1]["content"])
        call_models.append(str(kwargs["model"]))
        assert issubclass(kwargs["response_model"], ChapterUnitTestSet)
        return ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="填空题",
                    difficulty="基础",
                    target="定义域",
                    stem="函数允许输入的自变量集合称为 ______。",
                    options=["定义域", "值域", "对应关系", "函数值"],
                    answer="定义域",
                    basis="先识别题目问的是允许输入的集合，再对应定义域概念。",
                ),
                ChapterUnitTestItem(
                    type="选择题",
                    difficulty="进阶",
                    target="函数相等",
                    stem="判断两个函数相等时应同时比较什么？",
                    options=["函数名", "定义域和对应关系", "值域", "图像颜色"],
                    answer="定义域和对应关系",
                    basis="函数相等要求定义域相同且对应法则一致。",
                ),
            ],
        )

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1,
        chapter_title="函数",
        digest_mode="systematic",
        required_elements=["定义域", "函数相等"],
        chapter_end_practice_plan=[],
        body_markdown=body,
        min_items=2,
        max_items=2,
        llm_caller=fake_llm,
    )

    assert body in captured_body
    assert markdown.count("## 单元测试") == 1
    assert markdown.count("> [!QUESTION]") == 2
    assert markdown.count("> [!ANSWER]") == 2
    assert "**Q01｜填空题" in markdown
    assert "**选项**" not in markdown.split("**Q02", 1)[0]
    assert "- A. 函数名" in markdown
    assert unit_test_structure_issues(markdown) == []
    assert call_models == ["light", "primary"]


@pytest.mark.anyio
async def test_fixed_question_type_contract_reaches_generation_and_independent_review() -> None:
    contract = {
        "user_prompt": "每章严格6道单项选择题，每题4个选项且只有1个正确答案。",
        "writing_instructions": "全部采用单选，不出填空或短答；不增加新的知识主题。",
        "quantity_constraints": {"chapter_end_question_count": 6},
        "forbidden_scope": ["乘法"],
    }
    stages = []

    async def fake_llm(messages, **kwargs):
        prompt = messages[-1]["content"]
        contract_text = prompt.split("用户确认的需求与章节写作合同（固定题型、数量和主题边界优先）：\n", 1)[1].splitlines()[0]
        assert json.loads(contract_text) == contract
        stages.append(kwargs["extra_metadata"]["docgen_stage"])
        return ChapterUnitTestSet(chapter_index=1, items=[
            ChapterUnitTestItem(
                type="选择题", difficulty="基础", target=f"整数加法{index}", stem=f"计算 ${index}+1$。",
                options=[str(index + 1), str(index + 2), str(index + 3), str(index + 4)],
                answer=str(index + 1), basis=f"把{index}加1得到{index + 1}，其它结果均不相等。",
            ) for index in range(1, 7)
        ])

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1, chapter_title="整数加法", digest_mode="sprint",
        required_elements=["整数加法"], chapter_end_practice_plan=[],
        body_markdown="# 整数加法\n\n## 加一\n\n在原数上增加1。",
        min_items=6, max_items=6, writing_contract=contract, llm_caller=fake_llm,
    )
    assert stages == ["generate_chapter_unit_test", "review_chapter_unit_test"]
    assert markdown.count("｜选择题｜") == 6
    assert unit_test_structure_issues(markdown, expected_question_count=6) == []


@pytest.mark.anyio
async def test_unit_test_review_recomputes_wrong_answer_before_publish() -> None:
    calls = 0

    async def fake_llm(_messages, **_kwargs):
        nonlocal calls
        calls += 1
        answer = "$3$" if calls == 1 else "$2$"
        basis = "$1+1=3$。" if calls == 1 else "$1+1=2$。"
        return ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="填空题",
                    difficulty="基础",
                    target="整数加法",
                    stem="$1+1=$ ______。",
                    answer=answer,
                    basis=basis,
                )
            ],
        )

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1,
        chapter_title="整数加法",
        digest_mode="systematic",
        required_elements=["整数加法"],
        chapter_end_practice_plan=[],
        body_markdown="# 整数加法\n\n$1+1=2$。",
        min_items=1,
        max_items=1,
        llm_caller=fake_llm,
    )

    assert calls == 2
    assert "$1+1=2$。" in markdown
    assert "$1+1=3$。" not in markdown


@pytest.mark.anyio
async def test_unit_test_review_repairs_an_unusable_initial_structure_once() -> None:
    calls = 0
    review_prompt = ""

    async def fake_llm(messages, **_kwargs):
        nonlocal calls, review_prompt
        calls += 1
        if calls == 1:
            return ChapterUnitTestSet(chapter_index=1, items=[])
        review_prompt = str(messages[-1]["content"])
        return ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="短答题",
                    difficulty="基础",
                    target="函数定义域",
                    stem="什么是函数的定义域？",
                    answer="使函数有意义的自变量取值集合。",
                    basis="依据函数定义判断。",
                )
            ],
        )

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1,
        chapter_title="函数",
        digest_mode="systematic",
        required_elements=["定义域"],
        chapter_end_practice_plan=[],
        body_markdown="# 函数\n\n定义域是使函数有意义的自变量取值集合。",
        min_items=1,
        max_items=1,
        llm_caller=fake_llm,
    )

    assert calls == 2
    assert "unit-test model returned 0 usable items" in review_prompt
    assert "使函数有意义的自变量取值集合" in markdown


@pytest.mark.anyio
async def test_unit_test_review_retries_once_after_invalid_review_contract() -> None:
    calls = 0
    review_prompts: list[str] = []

    async def fake_llm(messages, **_kwargs):
        nonlocal calls
        calls += 1
        if calls >= 2:
            review_prompts.append(str(messages[-1]["content"]))
        answer = "错误选项" if calls == 2 else "完整正确选项"
        return ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="选择题",
                    difficulty="基础",
                    target="定义域",
                    stem="函数允许输入的集合称为什么？",
                    options=["完整正确选项", "值域", "函数值", "图像"],
                    answer=answer,
                    basis="依据定义判断。",
                )
            ],
        )

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1,
        chapter_title="函数",
        digest_mode="systematic",
        required_elements=["定义域"],
        chapter_end_practice_plan=[],
        body_markdown="# 函数\n\n## 定义域\n\n正文。",
        min_items=1,
        max_items=1,
        llm_caller=fake_llm,
    )

    assert calls == 3
    assert "unit-test model returned 0 usable items" in review_prompts[-1]
    assert unit_test_structure_issues(markdown) == []


@pytest.mark.anyio
async def test_valid_unit_test_survives_unavailable_review_with_visible_warning() -> None:
    calls = 0
    warnings: list[str] = []

    async def fake_llm(_messages, **_kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise LLMTimeoutError(timeout_s=1)
        return ChapterUnitTestSet(items=[ChapterUnitTestItem(
            type="短答题", target="函数定义域", stem="什么是函数定义域？",
            answer="函数允许输入的自变量集合。", basis="依据函数的定义。",
        )])

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1, chapter_title="函数", digest_mode="sprint",
        required_elements=["定义域"], chapter_end_practice_plan=[],
        body_markdown="# 函数\n\n## 定义域\n\n函数允许输入的自变量集合。",
        min_items=1, max_items=1, llm_caller=fake_llm, review_warnings=warnings,
    )

    assert calls == 3
    assert warnings and "未完成独立复核" in warnings[0]
    assert "未完成独立复核" in _prepare_chapter_markdown(markdown, title="函数")
    assert unit_test_structure_issues(markdown, expected_question_count=1) == []


def test_unreviewed_warning_is_restored_if_repair_replaced_the_test_section() -> None:
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(items=[ChapterUnitTestItem(
            type="短答题", target="定义域", stem="什么是函数定义域？",
            answer="函数允许输入的自变量集合。", basis="依据函数的定义。",
        )]), title="函数", min_items=1, max_items=1, fallback_targets=[],
    )
    warning = unit_tests.DEFERRED_UNIT_TEST_REVIEW_WARNING
    published = build_merged_markdown([{
        "chapter_index": 1, "title": "函数", "markdown": "# 函数\n\n## 定义域\n\n正文。\n\n" + unit_test,
        "quality_signals": {"warnings": [warning]},
    }])

    assert published.count(warning) == 1
    assert published.index(warning) < published.index("> [!QUESTION]")
    assert unit_test_structure_issues(published) == []


@pytest.mark.anyio
@pytest.mark.parametrize("bad_initial", [True, False])
async def test_review_outage_does_not_publish_invalid_or_rejected_initial_questions(bad_initial: bool) -> None:
    calls = 0

    async def fake_llm(_messages, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ChapterUnitTestSet(items=[] if bad_initial else [ChapterUnitTestItem(
                type="选择题", target="加法", stem="1+1是多少？",
                options=["1", "2", "3", "4"], answer="2", basis="1加1等于2。",
            )])
        if calls == 2 and not bad_initial:
            return ChapterUnitTestSet(items=[ChapterUnitTestItem(
                type="选择题", target="加法", stem="1+1是多少？",
                options=["1", "2", "3", "4"], answer="不在选项中", basis="重新检查。",
            )])
        raise LLMTimeoutError(timeout_s=1)

    with pytest.raises(unit_tests.ChapterUnitTestGenerationError):
        await generate_chapter_unit_test_markdown(
            chapter_index=1, chapter_title="加法", digest_mode="sprint",
            required_elements=["加法"], chapter_end_practice_plan=[],
            body_markdown="# 加法\n\n## 加一\n\n1加1等于2。",
            min_items=1, max_items=1, llm_caller=fake_llm,
        )


@pytest.mark.anyio
async def test_review_outage_does_not_reuse_duplicate_questions_across_batches() -> None:
    items = [ChapterUnitTestItem(
        type="短答题", target=f"知识点{i}", stem=f"解释知识点{i}。",
        answer=f"答案{i}。", basis=f"根据正文解释知识点{i}。",
    ) for i in range(12)]

    async def fake_llm(_messages, **kwargs):
        metadata = kwargs["extra_metadata"]
        if metadata["unit_test_batch_index"] == 1:
            return ChapterUnitTestSet(items=items)
        if metadata["docgen_stage"] == "generate_chapter_unit_test":
            return ChapterUnitTestSet(items=[items[0]])
        raise LLMTimeoutError(timeout_s=1)

    with pytest.raises(unit_tests.ChapterUnitTestGenerationError):
        await generate_chapter_unit_test_markdown(
            chapter_index=1, chapter_title="函数", digest_mode="sprint",
            required_elements=["函数"], chapter_end_practice_plan=[],
            body_markdown="# 函数\n\n## 基础\n\n正文。", min_items=13, max_items=13,
            writing_contract={"quantity_constraints": {"chapter_end_question_count": 13}},
            llm_caller=fake_llm,
        )


@pytest.mark.anyio
async def test_review_outage_keeps_complete_question_count_across_batches() -> None:
    items = [ChapterUnitTestItem(
        type="短答题", target=f"知识点{i}", stem=f"解释知识点{i}。",
        answer=f"答案{i}。", basis=f"根据正文解释知识点{i}。",
    ) for i in range(13)]

    async def fake_llm(_messages, **kwargs):
        metadata = kwargs["extra_metadata"]
        if metadata["unit_test_batch_index"] == 1:
            return ChapterUnitTestSet(items=items[:12])
        if metadata["docgen_stage"] == "generate_chapter_unit_test":
            return ChapterUnitTestSet(items=items[12:])
        raise LLMTimeoutError(timeout_s=1)

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1, chapter_title="函数", digest_mode="sprint",
        required_elements=["函数"], chapter_end_practice_plan=[],
        body_markdown="# 函数\n\n## 基础\n\n正文。", min_items=13, max_items=13,
        writing_contract={"quantity_constraints": {"chapter_end_question_count": 13}},
        llm_caller=fake_llm,
    )

    assert markdown.count("> [!QUESTION]") == 13
    assert markdown.count("未完成独立复核") == 1
    assert unit_test_structure_issues(markdown, expected_question_count=13) == []


@pytest.mark.anyio
async def test_unit_test_review_repairs_nested_presentation_markers_in_json_fields() -> None:
    calls = 0

    async def fake_llm(messages, **_kwargs):
        nonlocal calls
        calls += 1
        assert "展示布局全部由程序渲染器负责" in messages[0]["content"]
        if calls == 3:
            assert "stem 混入了 QUESTION/ANSWER 展示标记" in messages[-1]["content"]
        return ChapterUnitTestSet(items=[ChapterUnitTestItem(
            type="选择题", target="列表访问",
            stem=("[!QUESTION]\n" if calls == 2 else "") + '运行代码后输出什么？\n\n```python\nvalues = [1, 2]\nprint(values[1])\n```',
            options=["1", "2", "3", "4"], answer="2",
            basis=("[!ANSWER]\n" if calls == 2 else "") + "索引从0开始，索引1读取2。",
        )])

    markdown = await generate_chapter_unit_test_markdown(
        chapter_index=1, chapter_title="列表", digest_mode="sprint", required_elements=["列表访问"],
        chapter_end_practice_plan=[], body_markdown="# 列表\n\n## 访问\n\n索引从0开始。",
        min_items=1, max_items=1, writing_contract={"user_prompt": "答案放在可折叠ANSWER块。"}, llm_caller=fake_llm,
    )
    assert calls == 3
    assert markdown.count("> [!QUESTION]") == 1
    assert markdown.count("> [!ANSWER]") == 1
    assert unit_test_structure_issues(markdown) == []


def test_unit_test_contract_rejects_reversed_empty_and_floating_answers() -> None:
    malformed = (
        "# 函数\n\n## 单元测试\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> 先出现的游离答案。\n\n"
        "> [!QUESTION] **Q01｜填空题｜基础｜考点：定义域**\n>\n> **题目**\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> 定义域。\n\n"
        "**答案**：正文又重复一次答案。\n"
    )

    issues = unit_test_structure_issues(malformed)

    assert any("游离 ANSWER" in issue or "未配对" in issue for issue in issues)
    assert any("题干为空" in issue for issue in issues)
    assert any("跑出" in issue for issue in issues)


def test_publish_keeps_chapter_when_unit_test_quote_block_is_malformed() -> None:
    markdown = (
        "# 三角形与多边形\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q08｜短答题｜基础｜考点：多边形**\n>\n"
        "> **题目**\n>\n> 说明多边形内角和。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> 见公式。\n>\n"
        "> **解析步骤**\n>\n> 依据定义。\n\n"
        "题答块外的模型残留文本。\n"
    )

    published = _prepare_chapter_markdown(markdown, title="三角形与多边形")

    assert "题答块外的模型残留文本" in published
    assert "章末测试格式需要核对" in published
    assert "docgen_unit_test_contract_failed" not in published


def test_unit_test_contract_accepts_canonical_non_choice_pair() -> None:
    markdown = (
        "# 函数\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜填空题｜基础｜考点：定义域**\n>\n"
        "> 函数有意义的自变量取值集合称为 ______。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> 定义域。\n>\n"
        "> **解析步骤**\n>\n> 直接依据函数定义判断。\n"
    )

    assert unit_test_structure_issues(markdown) == []


@pytest.mark.parametrize("stem", [
    "列方程并求水流速度，检验答案是否符合实际范围。",
    "答案是否满足原方程的限制？请说明理由。",
    "比较两种方法，说明答案为什么一致。",
    "根据题中给定的参考答案定位错误并修正。",
])
def test_question_instructions_can_mention_answers_without_leaking_them(stem) -> None:
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(chapter_index=1, items=[ChapterUnitTestItem(
            type="短答题", difficulty="基础", target="解的检验",
            stem=stem, answer="满足实际范围。", basis="代入原式并核对取值限制。",
        )]),
        title="解的检验", min_items=1, max_items=1, fallback_targets=[],
    )

    assert unit_test_structure_issues(markdown) == []


@pytest.mark.parametrize("field", ["答案：6", "正确答案: 6", "**答案**", "**参考答案**：6", "参考答案"])
def test_question_blocks_still_reject_answer_fields(field) -> None:
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(chapter_index=1, items=[ChapterUnitTestItem(
            type="短答题", difficulty="基础", target="解的检验",
            stem=f"求水流速度。\n{field}", answer="6。", basis="列方程并求解。",
        )]),
        title="解的检验", min_items=1, max_items=1, fallback_targets=[],
    )

    assert any("把答案写进了 QUESTION" in issue for issue in unit_test_structure_issues(markdown))


def test_unit_test_renderer_normalizes_model_format_artifacts() -> None:
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="短答题",
                    difficulty="进阶",
                    target="换元积分",
                    stem=(
                        "当 x\\ne0 时计算\\n"
                        "$$\\int_0^1 2x\\cos(x^2)\\,dx$$\\n并说明换元。"
                    ),
                    answer="$\\sin 1$\\n。",
                    basis="1. 1. 令 $u=x^2$\\n2. 2. 同步换限并积分。",
                )
            ],
        ),
        title="定积分",
        min_items=1,
        fallback_targets=["换元积分"],
    )
    normalized = normalize_docgen_presentation(markdown, title="定积分")

    assert re.search(r"\\n(?![A-Za-z])", normalized) is None
    assert "x\\ne0 时" in normalized
    assert "$$" not in normalized
    assert "> 1. 令 $u=x^2$" in normalized
    assert "> 2. 同步换限并积分。" in normalized
    assert "1. 1." not in normalized
    assert "2. 2." not in normalized
    assert unit_test_structure_issues(normalized) == []


def test_unit_test_renderer_preserves_newline_escapes_in_python_strings() -> None:
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="短答题",
                    difficulty="基础",
                    target="Python 换行转义",
                    stem=r'说明 print("\n") 与 `print("\n")` 的输出效果。',
                    answer=r'两种写法都会输出字符串字面量 "\n" 表示的换行。',
                    basis=r'引号内的 "\n" 是 Python 换行转义，不能当作文档格式换行。',
                )
            ],
        ),
        title="Python 字符串",
        min_items=1,
        fallback_targets=[],
    )

    assert markdown.count(r'print("\n")') == 2
    assert markdown.count(r'"\n"') >= 4
    assert 'print(" ")' not in markdown


def test_fenced_code_in_unit_test_survives_full_document_merge() -> None:
    code = (
        "raw_values = ['72', 'abc', '58']\n"
        "valid_values = []\n"
        "for raw in raw_values:\n"
        "    if raw.isdigit():\n"
        "        valid_values.append(int(raw))\n"
        "\n"
        "valid_count = len(valid_values)\n"
        "reject_count = len(raw_values) - valid_count\n"
        "print(valid_count, reject_count)"
    )
    code_unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="选择题",
                    difficulty="进阶",
                    target="输入清洗与分类计数",
                    stem=(
                        "阅读代码后判断 valid_count 与 reject_count：\n\n"
                        "```python\n"
                        f"{code}\n"
                        "```"
                    ),
                    options=["2 和 1", "1 和 2", "3 和 0", "抛出异常"],
                    answer="2 和 1",
                    basis="isdigit 过滤掉 abc，剩余两个字符串可以转换为整数。",
                )
            ],
        ),
        title="输入清洗",
        min_items=1,
        max_items=1,
        fallback_targets=[],
    )
    plain_unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=2,
            items=[
                ChapterUnitTestItem(
                    type="短答题",
                    difficulty="基础",
                    target="返回值",
                    stem="函数如何返回计算结果？",
                    answer="使用 return 返回结果。",
                    basis="return 会结束当前函数并把结果交给调用方。",
                )
            ],
        ),
        title="函数返回值",
        min_items=1,
        max_items=1,
        fallback_targets=[],
    )
    first_chapter = "# 输入清洗\n\n## 分类计数\n\n正文。\n\n" + code_unit_test
    second_chapter = "# 函数返回值\n\n## 返回流程\n\n正文。\n\n" + plain_unit_test

    merged = build_merged_markdown(
        [
            {"chapter_index": 1, "title": "输入清洗", "markdown": first_chapter},
            {"chapter_index": 2, "title": "函数返回值", "markdown": second_chapter},
        ]
    )
    published_chapters = merged.split("\n\n---\n\n")

    assert len(published_chapters) == 2
    expected_block = "\n".join(f"> {line}" for line in f"```python\n{code}\n```".splitlines())
    assert expected_block in code_unit_test
    assert expected_block in published_chapters[0]
    assert all(unit_test_structure_issues(chapter) == [] for chapter in published_chapters)


@pytest.mark.parametrize("field", ["stem", "answer", "basis"])
def test_unit_test_code_keeps_executable_indentation_and_string_escapes(field, capsys) -> None:
    code = 'values = ["a", "b"]\nfor value in values:\n    print(value + "\\n", end="")'
    item = ChapterUnitTestItem(
        type="短答题", target="循环输出", stem="如何逐行输出列表元素？",
        answer="遍历列表并打印。", basis="循环依次取得两个元素。",
    )
    setattr(item, field, f"执行以下代码：\n\n```python\n{code}\n```\n\n观察输出。")
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(items=[item]), title="循环", min_items=1, fallback_targets=[],
    )
    published = build_merged_markdown([
        {"chapter_index": 1, "title": "循环", "markdown": "# 循环\n\n" + markdown},
    ])
    visible = re.sub(r"(?m)^> ?", "", published)
    rendered_code = re.search(r"```python\n(.*?)\n```", visible, re.DOTALL).group(1)
    assert rendered_code == code
    exec(compile(rendered_code, "<self-authored-question>", "exec"), {})
    assert capsys.readouterr().out == "a\nb\n"
    assert unit_test_structure_issues(published, expected_question_count=1) == []


def test_multiline_code_options_and_answer_keep_the_complete_choice_contract() -> None:
    options = [f"```python\nfor index in [{index}]:\n    print(index)\n```" for index in (0, 1, -1, -2)]
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(items=[ChapterUnitTestItem(
            type="选择题", target="循环输出", stem="哪段代码输出 1？",
            options=options, answer="B", basis="遍历只包含 1 的列表会输出 1。",
        )]), title="列表", min_items=1, fallback_targets=[],
    )
    assert markdown.count("```python") == 5
    assert unit_test_structure_issues(markdown, expected_question_count=1) == []
    label_answer = re.sub(
        r"(?s)(> \*\*答案\*\*\n>\n).*?(\n>\n> \*\*解析步骤\*\*)",
        r"\1> B\2", markdown,
    )
    normalized = unit_tests.normalize_unit_test_choice_answers(label_answer)
    assert normalized.count("```python") == 5
    answer_block = normalized.split("> **答案**\n>\n", 1)[1].split("> **解析步骤**", 1)[0]
    assert "\n".join(f"> {line}" for line in options[1].splitlines()) in answer_block
    assert unit_test_structure_issues(normalized, expected_question_count=1) == []


def test_explanation_steps_do_not_split_punctuation_inside_code() -> None:
    code = 'message = "1. first; 2. second"\nprint(message)'
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(items=[ChapterUnitTestItem(
            type="短答题", target="字符串", stem="这段程序输出什么？",
            answer="1. first; 2. second",
            basis=f"1. 执行程序：\n\n```python\n{code}\n```\n\n2. 核对字符串中的标点。",
        )]), title="字符串", min_items=1, fallback_targets=[],
    )
    published = build_merged_markdown([
        {"chapter_index": 1, "title": "字符串", "markdown": "# 字符串\n\n" + markdown},
    ])
    assert ">    ```python\n>    message = \"1. first; 2. second\"\n>    print(message)\n>    ```" in published
    assert unit_test_structure_issues(published) == []


def test_unit_test_choices_and_answer_keep_multiline_program_output() -> None:
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(items=[ChapterUnitTestItem(
            type="选择题", target="逐行输出", stem="运行循环后输出什么？",
            options=["cat\ndog\nfox", "fox\ndog\ncat", "cat", "0\n1\n2"],
            answer="cat\ndog\nfox", basis="每轮输出一个元素，print默认换行。",
        )]), title="循环", min_items=1, fallback_targets=[],
    )
    published = build_merged_markdown([
        {"chapter_index": 1, "title": "循环", "markdown": "# 循环\n\n" + markdown},
    ])
    assert "> - A. cat\n>   dog\n>   fox" in published
    assert "> **答案**\n>\n> cat\n> dog\n> fox" in published
    assert unit_test_structure_issues(published) == []


@pytest.mark.parametrize("marker", ["```", "~~~~"])
def test_quoted_code_examples_do_not_create_unit_test_protocol_fields(marker) -> None:
    example = f"{marker}markdown\n## 单元测试\n> [!ANSWER]\n**答案**\n- A. 示例\n{marker}"
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(items=[ChapterUnitTestItem(
            type="短答题", target="Markdown", stem="解释代码示例：\n\n" + example,
            answer="这些是示例文本。", basis="代码围栏中的文本不创建真实题答块。",
        )]), title="Markdown", min_items=1, fallback_targets=[],
    )
    body, final_test = unit_tests.split_final_unit_test_section("# Markdown\n\n正文。\n\n" + markdown)
    assert body == "# Markdown\n\n正文。"
    assert final_test.startswith("## 单元测试\n")
    assert unit_test_structure_issues(markdown, expected_question_count=1) == []


def test_unit_test_renderer_keeps_long_choice_answer_equal_to_full_option() -> None:
    full_option = (
        "读取时逐行检查列数和空值，再捕获 ValueError 转换成绩；写出时使用 utf-8、newline 参数、"
        "固定表头和 name、score 字段顺序，最后重新读取输出文件核对记录数量与字段内容完全一致。"
    )
    markdown = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=6,
            items=[
                ChapterUnitTestItem(
                    type="选择题",
                    difficulty="进阶",
                    target="CSV 清洗与写入",
                    stem="哪项方案能够完整处理 CSV？",
                    options=[full_option, "只捕获 Exception。", "不写表头。", "不检查空值。"],
                    answer=full_option,
                    basis="完整方案覆盖读取、校验、转换、写入和结果核验。",
                )
            ],
        ),
        title="文件与异常处理",
        min_items=1,
        max_items=1,
        fallback_targets=[],
    )

    assert markdown.count(full_option) == 2
    assert unit_test_structure_issues(markdown) == []


def test_append_unit_test_closes_truncated_body_code_fence_before_heading() -> None:
    body = "# Python 变量与分支\n\n## 输入转换\n\n```python\nage ="
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="短答题",
                    difficulty="基础",
                    target="输入转换",
                    stem="如何把年龄输入转换为整数？",
                    answer="使用 int(input())。",
                    basis="input 返回字符串，int 完成整数转换。",
                )
            ],
        ),
        title="Python 变量与分支",
        min_items=1,
        max_items=1,
        fallback_targets=[],
    )

    published = append_unit_test_markdown(body, unit_test)

    assert "```python\nage =\n```\n\n## 单元测试" in published
    assert unit_test_structure_issues(published) == []


def test_final_chapter_normalization_rejects_question_content_outside_callout() -> None:
    malformed = (
        "# 定积分\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜短答题｜进阶｜考点：换元积分**\n>\n"
        "> **题目**\n>\n> 计算\n> $$\n> \\int_0^1 2x\\,dx\n> $$\n\n"
        "，并说明理由。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> $1$。\n"
    )

    prepared = _prepare_chapter_markdown(malformed, title="定积分")
    assert "章末测试格式需要核对" in prepared and "，并说明理由。" in prepared


@pytest.mark.parametrize("block", ["QUESTION", "ANSWER"])
def test_final_chapter_normalization_quotes_loose_display_math(block: str) -> None:
    question = (
        "> [!QUESTION] **Q01｜短答题｜基础｜考点：方程**\n>\n"
        "> **题目**\n>\n> 求解方程。\n"
    )
    answer = "> [!ANSWER]\n>\n> **答案**\n>\n> $x=1$。\n>\n> **解析步骤**\n>\n> 两边同时减一。\n"
    math = "$$\nx+1=2\n$$\n"
    if block == "QUESTION":
        question += math + "> 写出结果。\n"
    else:
        answer += math

    published = _prepare_chapter_markdown(
        "# 方程\n\n## 单元测试\n\n" + question + "\n" + answer,
        title="方程",
    )

    assert "> $$\n> x+1=2\n> $$" in published
    assert unit_test_structure_issues(published) == []


@pytest.mark.parametrize("trailer", ["---", "<!-- end of chapter -->", "---\n\n<!-- end of chapter -->"])
def test_final_chapter_allows_harmless_trailing_markdown(trailer: str) -> None:
    markdown = (
        "# 方程\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜短答题｜基础｜考点：方程**\n>\n> **题目**\n>\n> 求解 $x+1=2$。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> $x=1$。\n>\n> **解析步骤**\n>\n> 两边减一。\n\n"
        + trailer + "\n"
    )

    assert unit_test_structure_issues(markdown) == []
    assert _prepare_chapter_markdown(markdown, title="方程")


def test_final_chapter_still_rejects_floating_answer_before_a_separator() -> None:
    markdown = (
        "# 方程\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜短答题｜基础｜考点：方程**\n>\n> **题目**\n>\n> 求解 $x+1=2$。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> $x=1$。\n>\n> **解析步骤**\n>\n> 两边减一。\n\n"
        "所以答案是 $x=1$。\n\n---\n"
    )

    prepared = _prepare_chapter_markdown(markdown, title="方程")
    assert "章末测试格式需要核对" in prepared and "所以答案是" in prepared


def test_final_chapter_still_rejects_floating_fenced_code_after_answer() -> None:
    markdown = (
        "# 方程\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜短答题｜基础｜考点：方程**\n>\n> **题目**\n>\n> 求解 $x+1=2$。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> $x=1$。\n>\n> **解析步骤**\n>\n> 两边减一。\n\n"
        "```text\n答案是 1\n```\n"
    )

    prepared = _prepare_chapter_markdown(markdown, title="方程")
    assert "章末测试格式需要核对" in prepared and "答案是 1" in prepared


def test_unclosed_display_math_cannot_consume_the_next_answer_block() -> None:
    markdown = (
        "# 方程\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜短答题｜基础｜考点：方程**\n>\n> **题目**\n>\n> 求解：\n"
        "$$\nx+1=2\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> $x=1$。\n>\n> **解析步骤**\n>\n> 两边减一。\n"
    )

    normalized = unit_tests.normalize_unit_test_callouts(markdown)
    assert "\n$$\nx+1=2\n" in normalized
    assert any("跑出" in issue for issue in unit_test_structure_issues(normalized))


def test_final_chapter_normalization_removes_duplicate_step_numbers() -> None:
    markdown = (
        "# 定积分\n\n## 单元测试\n\n"
        "> [!QUESTION]\n>\n> **Q01｜短答题｜基础｜考点：换元积分**\n>\n"
        "> **题目**\n>\n> 计算 $\\int_0^1 2x\\,dx$。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> $1$\n>\n> **解析步骤**\n>\n"
        "> 1. 1. 令 $u=x^2$\n"
        "> 2. 同步换限。2. 再完成积分\n"
        "> 3. 检查结果。3. 核对符号。4. 写出结论\n"
    )

    normalized = _prepare_chapter_markdown(markdown, title="定积分")

    assert "> 1. 令 $u=x^2$" in normalized
    assert "> 2. 同步换限。" in normalized
    assert "> 3. 再完成积分" in normalized
    assert "> 4. 检查结果。" in normalized
    assert "> 5. 核对符号。" in normalized
    assert "> 6. 写出结论" in normalized
    assert "1. 1." not in normalized
    assert "。2." not in normalized
    assert "。3." not in normalized
    assert "。4." not in normalized
    assert unit_test_structure_issues(normalized) == []


def test_final_chapter_ignores_unit_test_heading_inside_fenced_code() -> None:
    fence = "`" * 3
    markdown = (
        f"# Markdown 标题\n\n{fence}markdown\n"
        "# 示例语法\n\n## 单元测试\n\n这只是代码示例。\n"
        f"{fence}\n\n正文继续。"
    )

    normalized = _prepare_chapter_markdown(markdown, title="Markdown 标题")

    assert (
        f"{fence}markdown\n# 示例语法\n\n## 单元测试\n\n这只是代码示例。\n{fence}"
        in normalized
    )
    assert "正文继续。" in normalized


def test_strip_existing_unit_tests_preserves_fenced_markdown_example() -> None:
    fence = "`" * 3
    markdown = (
        f"# 正文\n\n{fence}md\n## 单元测试\n\n示例内容。\n{fence}\n\n"
        "## 单元测试\n\n需要移除的旧测试。"
    )

    stripped = strip_existing_unit_test_sections(markdown)

    assert f"{fence}md\n## 单元测试\n\n示例内容。\n{fence}" in stripped
    assert "需要移除的旧测试。" not in stripped

    canonical_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            items=[
                ChapterUnitTestItem(
                    target="Markdown 标题",
                    stem="二级标题使用几个井号？",
                    answer="两个井号。",
                    basis="Markdown 二级标题以两个井号开头。",
                )
            ]
        ),
        title="Markdown 标题",
        min_items=1,
        fallback_targets=[],
    )
    published = append_unit_test_markdown(markdown, canonical_test)

    assert f"{fence}md\n## 单元测试\n\n示例内容。\n{fence}" in published
    assert published.count("## 单元测试") == 2
    assert unit_test_structure_issues(published) == []


def test_published_unit_test_normalizer_does_not_rewrite_question_number_pairs() -> None:
    markdown = (
        "# 数列\n\n## 单元测试\n\n"
        "> [!QUESTION]\n>\n> **Q01｜填空题｜基础｜考点：数列项**\n>\n"
        "> （1）（1）的值是 ______。\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> 1。\n>\n"
        "> **解析步骤**\n>\n> 1. 根据数列定义判断。\n"
    )

    normalized = normalize_published_unit_test_sections(markdown)

    assert "（1）（1）的值是 ______。" in normalized
    assert "> 1. 根据数列定义判断。" in normalized


def test_unit_test_contract_rejects_duplicate_answer_fields() -> None:
    markdown = (
        "# 函数\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜短答题｜基础｜考点：函数定义**\n>\n"
        "> 什么是函数的定义域？\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> 使函数有意义的自变量集合。\n>\n"
        "> **答案**\n>\n> 定义域。\n"
    )

    issues = unit_test_structure_issues(markdown)

    assert any("重复出现 `**答案**`" in issue for issue in issues)


def test_unit_test_contract_rejects_choice_answer_outside_options() -> None:
    markdown = (
        "# 极限\n\n## 单元测试\n\n"
        "> [!QUESTION] **Q01｜选择题｜进阶｜考点：重要极限**\n>\n"
        "> $\\lim_{x\\to0}\\frac{\\sin 4x}{x}$ 的值是？\n>\n> **选项**\n>\n"
        "> - A. $4$\n> - B. $1$\n> - C. $0$\n> - D. $\\frac14$\n\n"
        "> [!ANSWER]\n>\n> **答案**\n>\n> $2$\n>\n"
        "> **解析步骤**\n>\n> 直接代入得到。\n"
    )

    issues = unit_test_structure_issues(markdown)

    assert any("答案必须与 A-D 中某个完整选项一致" in issue for issue in issues)


def test_unit_test_renderer_replaces_existing_unit_test_section_once() -> None:
    body = (
        "# 统计量\n\n"
        "## 平均数\n\n"
        "平均数反映整体水平。\n\n"
        "## 6.7 章末单元测试\n\n"
        "旧测试。\n\n"
        "## 中位数\n\n"
        "中位数反映中间位置。\n"
    )
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    target="平均数",
                    stem="给出平均数的计算方法。",
                    answer="总和除以个数。",
                    basis="先求和，再除以样本数。",
                )
            ],
        ),
        title="统计量",
        min_items=1,
        fallback_targets=["中位数"],
    )

    markdown = append_unit_test_markdown(body, unit_test)

    assert "旧测试" not in strip_existing_unit_test_sections(body)
    assert markdown.count("## 单元测试") == 1
    assert '<div class="atm-unit-tests"' not in markdown
    assert "> [!QUESTION]" in markdown
    assert "> [!ANSWER]" in markdown
    assert "**1 题覆盖**" in markdown
    assert "短答题" in markdown
    assert "**答案**" in markdown
    assert "**解析步骤**" in markdown
    assert "总和除以个数。" in markdown
    assert "###" not in unit_test
    assert "> **答案与依据**" not in unit_test
    assert "**判定依据**" not in unit_test


def test_unit_test_renderer_strips_body_writer_test_and_recap_sections() -> None:
    body = (
        "# 三角形全等\n\n"
        "## 全等判定条件\n\n"
        "SSS、SAS、ASA 都可以作为判定条件。\n\n"
        "## 单元小测\n\n"
        "旧的小测题。\n\n"
        "## 小结式检查清单与单元测试\n\n"
        "旧的小结清单和测试。\n"
    )

    stripped = strip_existing_unit_test_sections(body)
    markdown = append_unit_test_markdown(
        body,
        render_unit_test_markdown(
            ChapterUnitTestSet(
                chapter_index=1,
                items=[
                    ChapterUnitTestItem(
                        target="全等判定条件",
                        stem="说明 SSS 判定条件。",
                        answer="三边分别相等。",
                        basis="SSS 要求三组对应边分别相等。",
                    )
                ],
            ),
            title="三角形全等",
            min_items=1,
            fallback_targets=["全等判定条件"],
        ),
    )

    assert "## 全等判定条件" in stripped
    assert "旧的小测题" not in stripped
    assert "旧的小结清单和测试" not in stripped
    assert markdown.count("## 单元测试") == 1
    assert "单元小测" not in markdown
    assert "小结式检查清单" not in markdown


def test_unit_test_renderer_normalizes_raw_and_escaped_latex_options() -> None:
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="single_choice",
                    difficulty="medium",
                    target="复合函数定义域",
                    stem=r"已知函数 f(x) 的定义域为 [0, 2]，则函数 f(x^2) 的定义域为：",
                    options=[r"[0, 4]", r"[0, \sqrt{2}]", r"[-\sqrt{2}, \sqrt{2}]", r"\frac14"],
                    answer=r"[-\sqrt{2}, \sqrt{2}]",
                    basis=r"需要满足 0 \leq x^2 \leq 2。",
                ),
                ChapterUnitTestItem(
                    type="single_choice",
                    difficulty="medium",
                    target="连续定义",
                    stem=r"函数 f(x) 在 x_0 处连续的充要条件是哪一项？",
                    options=[
                        r"\|$$\lim_{x \to x_0} f(x)$$ 存在",
                        r"\|$$f(x_0)$$ 有定义",
                        r"\|$$\lim_{x \to x_0} f(x)=f(x_0)$$",
                        r"\|$$\lim_{x \to x_0^-} f(x)=\lim_{x \to x_0^+} f(x)$$",
                    ],
                    answer=r"C. $$\lim_{x \to x_0} f(x)=f(x_0)$$",
                    basis=r"连续要求极限存在、函数值存在，并且二者相等。",
                ),
            ],
        ),
        title="函数",
        min_items=2,
        fallback_targets=[],
    )

    assert r"$[0, \sqrt{2}]$" in unit_test
    assert r"$[-\sqrt{2}, \sqrt{2}]$" in unit_test
    assert r"$\frac14$" in unit_test
    assert r"$0 \leq x^2 \leq 2$" in unit_test
    assert r"\|$$" not in unit_test
    assert r"$\lim_{x \to x_0} f(x)=f(x_0)$" in unit_test
    assert r"$\lim_{x \to x_0^-} f(x)=\lim_{x \to x_0^+} f(x)$" in unit_test
    assert r"..." not in unit_test
    assert "…" not in re.search(r"> - C\..+", unit_test).group(0)


def test_unit_test_renderer_keeps_decimal_steps_and_code_options_readable() -> None:
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="错因辨析",
                    difficulty="进阶",
                    target="错误定位：int 转换失败",
                    stem='下面代码在用户输入 "abc" 时会出错。哪一项给出了正确的错误类型和修正关键句？ age = int(input("请输入年龄：")) print(age)',
                    options=[
                        'ValueError；age_text = input("请输入年龄：").strip(); if age_text.isdigit(): age = int(age_text)',
                        'FileNotFoundError；with open("age.txt", "r") as f: age = f.read()',
                        'ZeroDivisionError；if len(age) != 0: print(age)',
                        'TypeError；age = str(input("请输入年龄：")); print(age)',
                    ],
                    answer='ValueError；age_text = input("请输入年龄：").strip(); if age_text.isdigit(): age = int(age_text)',
                    basis="1. input() 得到字符串。 2. int(\"abc\") 不能转换为整数。 3. 平均值示例为 270 / 3 = 90.0。 4. 应先判断再转换。",
                )
            ],
        ),
        title="Python 入门",
        min_items=1,
        fallback_targets=[],
    )

    assert "str…" not in unit_test
    assert "print…" not in unit_test
    assert 'age_text = input("请输入年龄：").strip()' in unit_test
    assert "270 / 3 = 90.0" in unit_test
    assert "> 5. 0" not in unit_test


def test_unit_test_renderer_removes_fill_blank_options_and_resolves_letter_answer() -> None:
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="填空题",
                    difficulty="基础",
                    target="对称轴、顶点与最值",
                    stem=r"函数 $y=x^2-4x+1$ 的对称轴是____，顶点是____，最小值是____。",
                    options=[r"$x=2$，$(2,-3)$，$-3$"],
                    answer="A",
                    basis=r"配方得到 $y=(x-2)^2-3$。",
                )
            ],
        ),
        title="二次函数",
        min_items=1,
        fallback_targets=[],
    )

    assert "**Q01｜填空题｜基础｜考点：对称轴、顶点与最值**" in unit_test
    assert "**选项**" not in unit_test
    assert "> A\n" not in unit_test
    assert r"$x=2$，$(2,-3)$，$-3$" in unit_test


def test_unit_test_renderer_normalizes_metadata_and_keeps_four_options() -> None:
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="single_choice",
                    difficulty="hard",
                    target="函数单调性",
                    stem="下列哪一项最能判断函数单调性？",
                    options=["定义域", "函数值变化方向", "图像颜色", "函数名称"],
                    answer="函数值变化方向",
                    basis="单调性看自变量变化时函数值的变化方向。",
                ),
                ChapterUnitTestItem(
                    type="概念判断",
                    difficulty="基础",
                    target="函数相等判定",
                    stem="关于函数相等，哪一项正确？",
                    options=["定义域相同且对应法则相同", "只看表达式一样", "只看图像相似", "只看函数名一致"],
                    answer="定义域相同且对应法则相同",
                    basis="函数相等需要定义域和对应关系同时一致。",
                ),
                ChapterUnitTestItem(
                    type="错因辨析",
                    difficulty="进阶",
                    target="复合函数定义域",
                    stem="求复合函数定义域时，哪一项最容易导致错误？",
                    options=["忘记内层函数值域限制", "先写外层条件", "列不等式", "检查端点"],
                    answer="忘记内层函数值域限制",
                    basis="复合函数需要同时满足内层表达式和外层定义域。",
                ),
            ],
        ),
        title="函数",
        min_items=3,
        fallback_targets=[],
    )

    assert "**Q01｜选择题｜挑战｜考点：函数单调性**" in unit_test
    assert "**Q02｜概念判断｜基础｜考点：函数相等判定**" in unit_test
    assert "**Q03｜错因辨析｜进阶｜考点：复合函数定义域**" in unit_test
    assert unit_test.count("- A.") == 1
    assert unit_test.count("- B.") == 1
    assert unit_test.count("- C.") == 1
    assert unit_test.count("- D.") == 1


def test_unit_test_renderer_keeps_generated_items_without_filling_type_diversity() -> None:
    unit_test = render_unit_test_markdown(
        ChapterUnitTestSet(
            chapter_index=1,
            items=[
                ChapterUnitTestItem(
                    type="短答题",
                    difficulty="基础",
                    target=f"知识点 {index}",
                    stem=f"解释知识点 {index}。",
                    answer="按正文作答。",
                    basis="说清条件和结论。",
                )
                for index in range(1, 7)
            ],
        ),
        title="函数",
        min_items=4,
        max_items=4,
        fallback_targets=["函数定义", "对应关系", "函数值"],
    )

    assert unit_test.count("**Q") == 4
    assert "**4 题覆盖**" in unit_test
    question_types = set(re.findall(r"Q\d+｜([^｜]+)｜", unit_test))
    assert question_types == {"短答题"}


def test_published_unit_test_normalizer_keeps_html_unit_test_block() -> None:
    markdown = (
        "# 圆与切线\n\n"
        "## 切线判定\n\n"
        "经过圆上一点且垂直半径的直线是切线。\n\n"
        "## 单元测试\n\n"
        '<div class="atm-unit-tests" data-unit-test-count="1">\n'
        '<article class="atm-unit-test-card">\n'
        '<details class="atm-unit-test-answer">\n'
        "<summary>查看答案与判定依据</summary>\n"
        "<p>答案内容</p>\n"
        "</details>\n"
        "</article>\n"
        "</div>\n\n"
        "## 不应保留的后续标题\n\n"
        "这段不应留在单元测试之后。\n"
    )

    normalized = normalize_published_unit_test_sections(markdown)

    assert normalized.count("## 单元测试") == 1
    assert '<div class="atm-unit-tests" data-unit-test-count="1">' in normalized
    assert '<details class="atm-unit-test-answer">' in normalized
    assert "查看答案与判定依据" in normalized
    assert "不应保留的后续标题" not in normalized


def test_published_unit_test_normalizer_restores_missing_standard_heading() -> None:
    markdown = (
        "# 平行线与角\n\n"
        "## 图形识别与小测\n\n"
        "先识别截线和角的位置。\n\n"
        "| 题号 | 训练点 | 题目 / 任务 | 答案与判定依据 |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | 同位角 | 识别同位角。 | 位置相同。 |\n"
    )

    normalized = normalize_published_unit_test_sections(markdown)

    assert "## 图形识别与小测" in normalized
    assert normalized.count("## 单元测试") == 1
    assert normalized.index("## 单元测试") < normalized.index("| 题号 | 训练点 | 题目 / 任务 | 答案与判定依据 |")


def test_published_unit_test_normalizer_removes_recap_sections() -> None:
    cases = [
        ("单元测试与快速自检", "旧自检内容。"),
        ("小结式检查清单", "做题前、做题中、做题后各检查一次。"),
        ("本章收口", "本章已经学完，最后回看一下。"),
        ("本章学习回看", "你应该形成三种直观。"),
    ]

    for recap_title, recap_body in cases:
        markdown = (
            "# 三角形全等\n\n"
            "## 全等证明路径\n\n"
            "先找对应关系，再选择判定条件。\n\n"
            f"## {recap_title}\n\n"
            f"{recap_body}\n\n"
            "## 单元测试\n\n"
            "| 题号 | 训练点 | 题目 / 任务 | 答案与判定依据 |\n"
            "| --- | --- | --- | --- |\n"
            "| 1 | 对应关系 | 写出对应顶点。 | 先看已知相等条件。 |\n"
        )

        normalized = normalize_published_unit_test_sections(markdown)

        assert f"## {recap_title}" not in normalized
        assert recap_body not in normalized
        assert "## 全等证明路径" in normalized
        assert normalized.count("## 单元测试") == 1


def test_published_unit_test_normalizer_promotes_h3_test_table_to_final_h2() -> None:
    markdown = (
        "# 圆与切线\n\n"
        "## 识图对照与错因回看\n\n"
        "先标圆心、切点和切线。\n\n"
        "### 单元测试\n"
        "围绕本章核心概念完成测试。\n\n"
        "### 快速自测\n"
        "1. 过圆上一点的直线一定是切线吗？\n\n"
        "| 题号 | 训练点 | 题目 / 任务 | 答案与判定依据 |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | 切线判定 | 判断 l 是否为切线。 | 经过切点且垂直半径。 |\n"
        "\n### 图示辨析补充\n"
        "这段属于正文补充，不应放在章末测试后。\n"
    )

    normalized = normalize_published_unit_test_sections(markdown)

    assert "### 单元测试" not in normalized
    assert "### 快速自测" not in normalized
    assert "图示辨析补充" not in normalized
    assert normalized.count("## 单元测试") == 1
    assert normalized.rstrip().endswith("| 1 | 切线判定 | 判断 l 是否为切线。 | 经过切点且垂直半径。 |")
