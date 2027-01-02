from __future__ import annotations

import json
import re
from html import unescape
from html.parser import HTMLParser

import pytest
from gh_slate.codec.meta import MetaSnapshot
from gh_slate.rendering.jinja import render_jinja
from jsonschema import Draft202012Validator, ValidationError

from nyanpasu.config import NyanpasuConfig
from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR, ReviewMessage, disclosure_footer

REVIEW_URL = "https://github.com/redai-studio/Relax/pull/425#pullrequestreview-5466052458"


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.href: str | None = None
        self.label: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.label = []

    def handle_data(self, data: str) -> None:
        if self.href is not None:
            self.label.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.href is not None:
            self.links.append((self.href, "".join(self.label)))
            self.href = None


@pytest.fixture
def report() -> dict:
    return json.loads((TEMPLATES_DIR / "review.example.json").read_text())


def render(report: dict, meta: MetaSnapshot | None = None) -> tuple[str, list[tuple[str, str]]]:
    source = (TEMPLATES_DIR / "review.md.j2").read_text()
    output = render_jinja(source, data=report, meta=meta or MetaSnapshot.local("nyanpasu-review"))
    parser = Links()
    parser.feed(output)
    return output, parser.links


def test_completed_review_needs_no_simplification_audit(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    report.pop("simplification")
    report.pop("ci")
    report.update(status="approved", findings={})

    # A completed deeper correctness investigation does not require deletion/retention paperwork.
    validator.validate(report)
    output, _ = render(report)
    assert "✅ 已通过" in output
    assert "提交范围" not in output
    assert "改进建议" not in output

    # Removing that audit gate must not allow approval of unfinished coverage.
    for stage in ("general", "deep"):
        report["stages"][stage]["status"] = "running"
        with pytest.raises(ValidationError):
            validator.validate(report)
        report["stages"][stage]["status"] = "completed"


def test_approval_distinguishes_review_and_ci_heads(report: dict) -> None:
    report.update(status="approved", findings={})
    review_head = report["source"]["head_sha"]
    ci_head = "a" * 40
    report["ci"]["source"]["head_sha"] = ci_head
    output, _ = render(report)
    assert "**审查状态：** ✅ 已通过（仅限下方审查版本，CI 检查版本不同）" in output
    assert f"**审查版本：** {review_head}" in output
    assert f"**检查版本：** {ci_head}" in output

    # A job can test a synthetic merge commit even when both PR heads match.
    report["source"]["head_sha"] = ci_head
    assert "CI 检查版本不同" not in render(report)[0]


def test_findings_can_be_delivered_before_general_completion(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    report.pop("simplification")
    report.update(status="reviewing", summary="已确认配置状态问题；恢复路径仍在检查。")
    report["stages"]["general"].update(status="running", summary="配置入口已查；恢复路径待查。")
    report["stages"]["deep"].update(status="pending", summary="尚未选择额外调查。")

    validator.validate(report)
    output, links = render(report)
    finding = report["findings"]["F1"]
    assert (finding["url"], finding["title"]) in links
    assert report["summary"] in output
    assert "✅ 已通过" not in output


def test_review_focus_is_visible_between_summary_and_stages(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    focus = report["review_focus"]
    focus.pop("architecture_diagram")
    focus["interfaces"]["env"]["APP_CONFIG"] = {"change": "新增配置路径。", "url": REVIEW_URL}
    validator.validate(report)
    output, links = render(report)
    section = unescape(output.split("#### 用户接口\n\n")[1].split("\n\n")[0])

    assert [line.split("：")[0] for line in section.splitlines()] == [
        "- CLI 选项变更",
        "  - <code>--reload</code>",
        "- 环境变量变更",
        "  - <code>APP_CONFIG</code>",
        "  - <code>APP_RELOAD</code>",
        "- 公开 API 变更",
        "  - <code>ConfigStore.reload()</code>",
    ]
    assert "新增配置路径。" in section
    assert (REVIEW_URL, "依据") in links
    assert output.index(report["summary"]) < output.index("#### 用户接口") < output.index("#### 架构与模块关系")
    assert output.index("#### 架构与模块关系") < output.index("<th>审查阶段</th>")
    assert "```mermaid" not in output
    assert "#### 其他重点" not in output

    report.pop("review_focus")
    validator.validate(report)
    assert "### 审查重点" not in render(report)[0]
    report.update(status="reviewing")
    report["stages"]["general"]["status"] = "running"
    validator.validate(report)
    assert "### 审查重点" not in render(report)[0]


def test_interface_groups_require_named_external_entries(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    focus = report["review_focus"]
    entry = focus["interfaces"]["cli"]["--reload"]
    for invalid in (
        ["升级内部依赖。"],
        {"dependency": {"wheel": entry}},
        {"cli": {"升级内部依赖": entry}},
        {"env": {"FIRST, SECOND": entry}},
        {"config": {}},
        {"config": {"reload": {"change": "新增配置项。"}}},
    ):
        focus["interfaces"] = invalid
        with pytest.raises(ValidationError):
            validator.validate(report)


def test_architecture_diagram_renders_above_its_review_notes(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    focus = report["review_focus"]
    validator.validate(report)
    output, _ = render(report)
    assert f"#### 架构与模块关系\n\n```mermaid\n{focus['architecture_diagram']}\n```\n\n- " in output

    report["review_focus"] = {"architecture_diagram": focus["architecture_diagram"]}
    validator.validate(report)
    output, _ = render(report)
    assert f"#### 架构与模块关系\n\n```mermaid\n{focus['architecture_diagram']}\n```" in output
    assert "#### 用户接口" not in output and "#### 相似 PR" not in output


@pytest.mark.parametrize("section", ["architecture", "other"])
def test_focus_links_keep_labels_and_adjacent_prose_out_of_the_url(report: dict, section: str) -> None:
    first = {"label": "重启策略", "url": "https://example.com/controller.py#L2017-L2043"}
    second = {"label": "共享状态 <T>", "url": "https://example.com/recovery.py?a=1&b=2#L133-L142"}
    point = {"parts": [first, "根据 Advantages 是否持有", second, "决定重建范围。"]}
    report["review_focus"] = {"interfaces": {}, "similar_prs": [], section: [point, "检查回退路径。"]}
    Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text())).validate(report)

    output, links = render(report)
    assert [(url, label) for url, label in links if url in (first["url"], second["url"])] == [
        (first["url"], first["label"]),
        (second["url"], second["label"]),
    ]
    visible = unescape(re.sub(r"<[^>]+>", "", output))
    assert "- 重启策略根据 Advantages 是否持有共享状态 <T>决定重建范围。\n- 检查回退路径。" in visible


def test_focus_rejects_inline_markdown_and_incomplete_named_links(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    markdown = f"[重启策略]({REVIEW_URL})根据"
    for invalid in (
        markdown,
        {"parts": [markdown, {"label": "依据", "url": REVIEW_URL}]},
        {"parts": []},
        {"parts": [{"label": "策略"}]},
        {"parts": [{"label": " ", "url": REVIEW_URL}]},
        {"parts": [{"label": "策略", "url": "relative/path"}]},
    ):
        report["review_focus"]["architecture"] = [invalid]
        with pytest.raises(ValidationError):
            validator.validate(report)


def test_internal_change_keeps_its_focus_without_inventing_an_interface_or_architecture_change(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    focus = {"other": ["写入失败时是否保留上一次的快照？"]}
    report["review_focus"] = focus
    validator.validate(report)
    output, _ = render(report)
    assert "#### 用户接口" not in output
    assert "#### 架构与模块关系" not in output
    assert "#### 其他重点\n\n- 写入失败时是否保留上一次的快照？" in output


def test_similar_pr_links_and_relationships_appear_in_review_focus(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    match = report["review_focus"]["similar_prs"][0]
    report["review_focus"] = {"interfaces": {}, "similar_prs": [match]}
    report.pop("simplification")
    validator.validate(report)

    output, links = render(report)
    assert output.index("### 审查重点") < output.index("#### 相似 PR") < output.index("<th>审查阶段")
    assert (match["url"], match["url"]) in links
    assert match["relationship"] in output
    assert "相关 PR" not in output and "改进建议" not in output

    del match["relationship"]
    with pytest.raises(ValidationError, match="relationship"):
        validator.validate(report)


@pytest.mark.parametrize("matches, notice", [([], "未找到相似 PR。"), (None, "尚未完成相似 PR 检索。")])
def test_similar_pr_lookup_distinguishes_no_matches_from_incomplete(
    report: dict, matches: list | None, notice: str
) -> None:
    report["review_focus"]["similar_prs"] = matches
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    validator.validate(report)
    assert f"#### 相似 PR\n\n{notice}" in render(report)[0]
    del report["review_focus"]["similar_prs"]
    validator.validate(report)
    assert "#### 相似 PR" not in render(report)[0]


def test_production_suggestion_links_to_one_inline_discussion(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    validator.validate(report)
    output, links = render(report)
    finding = report["findings"]["F1"]
    assert "#discussion_r" in finding["url"]
    assert links.count((finding["url"], finding["title"])) == 1
    assert output.count("精简建议（非阻塞）") == 1
    assert "改进建议" not in output and "生产代码" not in output

    report["simplification"]["production"] = report["simplification"]["tests"]
    with pytest.raises(ValidationError, match="production"):
        validator.validate(report)


def test_only_test_suggestions_have_a_separate_section(report: dict) -> None:
    record = report["simplification"]["tests"]
    record["status"] = "recommended"
    record["entries"][0]["decision"] = "merge"
    Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text())).validate(report)
    output, _ = render(report)
    assert output.count("### 改进建议（非阻塞）") == 1
    assert "💡 测试 · 1 条建议" in output
    assert record["entries"][0]["evidence"] in output
    assert "生产代码" not in output


def test_no_actionable_improvement_hides_section_but_preserves_discussion_history(report: dict) -> None:
    record = report["simplification"]["tests"]
    report["findings"]["F1"]["status"] = "resolved"
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    validator.validate(report)

    output, links = render(report)
    assert "改进建议" not in output
    assert "💡" not in output
    assert record["summary"] not in output
    finding = report["findings"]["F1"]
    assert (finding["url"], finding["title"]) in links


@pytest.mark.parametrize("status", ["pending", "running", "incomplete"])
def test_unfinished_simplification_is_not_advertised_as_a_suggestion(report: dict, status: str) -> None:
    report.update(status="approved", findings={})
    report["simplification"] = {"tests": {"status": status, "summary": "调用方的兼容性仍待核实。", "entries": []}}
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    validator.validate(report)

    output, _ = render(report)
    assert "✅ 已通过" in output
    assert "#### 精简" in output
    assert "调用方的兼容性仍待核实。" in output
    assert "💡" not in output
    assert "条建议" not in output


@pytest.mark.parametrize("invalid", ["empty", "retain", "unconfirmed"])
def test_simplification_marker_requires_explicit_actionable_outcome(report: dict, invalid: str) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    record = report["simplification"]["tests"]
    record["status"] = "recommended"
    record["entries"][0]["decision"] = "merge"
    if invalid == "empty":
        record["entries"] = []
    elif invalid == "retain":
        record["entries"][0]["decision"] = "retain"
    else:
        # Old completed records must be reclassified before adopting the new definition.
        record["status"] = "completed"
    with pytest.raises(ValidationError):
        validator.validate(report)


@pytest.mark.parametrize(
    "path",
    [
        ("summary",),
        ("review_focus", "architecture", 0),
        *(("stages", stage, "summary") for stage in ("general", "deep")),
        *(("ci", "failures", "check:12345", field) for field in ("summary", "evidence", "next_step")),
        ("simplification", "tests", "summary"),
        *(
            ("simplification", "tests", "entries", 0, field)
            for field in ("scope", "contract", "alternative", "evidence")
        ),
    ],
)
def test_free_prose_links_preserve_review_anchor(report: dict, path: tuple) -> None:
    report["simplification"]["tests"]["status"] = "recommended"
    report["simplification"]["tests"]["entries"][0]["decision"] = "merge"
    parent = report
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = f"第二轮增量审查完成，结论 APPROVE（{REVIEW_URL}）："

    _, links = render(report)

    assert (REVIEW_URL, REVIEW_URL) in links


def test_summary_links_preserve_queries_and_keep_code_literal(report: dict) -> None:
    url = "https://example.com/report?first=1&second=2#evidence"
    report["summary"] = f"证据（{url}）；复核 {REVIEW_URL}。代码 `{url}`；<script>alert(1)</script>"

    output, links = render(report)

    assert links.count((url, url)) == 1
    assert (REVIEW_URL, REVIEW_URL) in links
    assert "<script>" not in output


def test_target_branch_preserves_complete_destination(report: dict) -> None:
    meta = MetaSnapshot.from_json(
        {
            "host": "github.com",
            "repository": {
                "owner": "redai-studio",
                "name": "Relax",
                "full_name": "redai-studio/Relax",
                "url": "https://github.com/redai-studio/Relax",
            },
            "target": {
                "kind": "pull_request",
                "number": 425,
                "id": "PR_example",
                "url": "https://github.com/redai-studio/Relax/pull/425",
            },
            "slate": {"name": "nyanpasu-review"},
        }
    )

    _, links = render(report, meta)

    assert ("https://github.com/redai-studio/Relax/tree/main", "main") in links


def test_small_review_keeps_the_pinned_source_without_empty_sections(report: dict) -> None:
    minimal: dict = {
        "source": report["source"],
        "disclosure": report["disclosure"],
        "status": "approved",
        "summary": "只删除了文档字符串后的空行。",
        "findings": {},
    }
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    for board in (minimal, {**minimal, "review_focus": {"interfaces": {}}}):
        validator.validate(board)
        text, _ = render(board)
        assert "✅ 已通过" in text and minimal["summary"] in text
        assert minimal["source"]["head_sha"] in text and "Powered by" in text
        for label in ("审查重点", "相似 PR", "审查阶段", "审查发现"):
            assert label not in text
    finding = dict(report["findings"]["F1"], status="unresolved")
    with pytest.raises(ValidationError):
        validator.validate({**minimal, "findings": {"F1": finding}})
    with pytest.raises(ValidationError):
        validator.validate({**minimal, "status": "changes_requested"})


@pytest.mark.parametrize("priority", ["P1", "P2", "P3"])
def test_message_uses_the_same_badge_as_the_dashboard(report: dict, priority: str) -> None:
    runtime = NyanpasuConfig().resolve_execution()
    report["findings"]["F1"].update(priority=priority)
    msg = ReviewMessage.model_validate({"body": "原因。", "finding": {"priority": priority, "title": "调用会失败"}})
    badge, rest = msg.render(runtime).split(" **", 1)
    assert badge.startswith("<picture>") and badge in render(report)[0]
    assert rest == f"{priority} · 调用会失败**\n\n原因。\n\n{disclosure_footer(runtime)}"
    assert ReviewMessage(body="可以合入。").render(runtime) == f"可以合入。\n\n{disclosure_footer(runtime)}"
