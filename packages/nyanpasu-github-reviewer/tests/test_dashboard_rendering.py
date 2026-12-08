from __future__ import annotations

import json
from html.parser import HTMLParser

import pytest
from gh_slate.codec.meta import MetaSnapshot
from gh_slate.rendering.jinja import render_jinja
from jsonschema import Draft202012Validator, ValidationError

from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR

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
    report["review_focus"] = {
        "interfaces": ["启动参数新增重载选项。", "部署环境新增重载开关。", "调用方可主动重载配置。"],
        "architecture": ["文件监听器将变更交给配置存储；处理器读取最近一次成功解析的配置。"],
    }
    validator.validate(report)
    output, _ = render(report)
    interfaces = "\n".join(f"- {point}" for point in report["review_focus"]["interfaces"])
    architecture = report["review_focus"]["architecture"][0]
    section = f"### 审查重点\n\n#### 用户接口\n\n{interfaces}\n\n#### 架构与模块关系\n\n- {architecture}"
    assert output.index(report["summary"]) < output.index(section) < output.index("<th>审查阶段</th>")
    assert "```mermaid" not in output
    assert "#### 其他重点" not in output

    report.pop("review_focus")
    with pytest.raises(ValidationError, match="review_focus"):
        validator.validate(report)
    report.update(status="reviewing")
    report["stages"]["general"]["status"] = "running"
    validator.validate(report)
    assert "### 审查重点" not in render(report)[0]


def test_architecture_diagram_renders_above_its_review_notes(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    focus = report["review_focus"]
    validator.validate(report)
    output, _ = render(report)
    assert f"#### 架构与模块关系\n\n```mermaid\n{focus['architecture_diagram']}\n```\n\n- " in output

    del focus["architecture"]
    with pytest.raises(ValidationError, match="architecture"):
        validator.validate(report)


def test_internal_change_keeps_its_focus_without_inventing_an_interface_or_architecture_change(report: dict) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    focus = {"interfaces": [], "other": ["写入失败时是否保留上一次的快照？"]}
    report["review_focus"] = focus
    validator.validate(report)
    output, _ = render(report)
    assert "#### 用户接口\n\n用户接口无变动。" in output
    assert "#### 架构与模块关系" not in output
    assert "#### 其他重点\n\n- 写入失败时是否保留上一次的快照？" in output
    for incomplete in ({"interfaces": []}, {"other": focus["other"]}):
        with pytest.raises(ValidationError):
            validator.validate({**report, "review_focus": incomplete})


@pytest.mark.parametrize("status", ["analyzing", "recommended", "no_action", "incomplete"])
def test_related_pr_advice_requires_concrete_choices_and_remains_nonblocking(report: dict, status: str) -> None:
    report.update(status="approved", findings={})
    report.pop("simplification")
    comparison = {"status": status, "summary": "两个 PR 均优化离线 SFT 快照。"}
    if status == "recommended":
        comparison.update(
            related_prs=[
                {
                    "url": "https://github.com/redai-studio/Relax/pull/447",
                    "head_sha": "a" * 40,
                    "base_ref": "main",
                    "merge_base_sha": "b" * 40,
                }
            ],
            implementation="可先合较小的快照优化；也可优先合入覆盖初始化的完整实现，由维护者选择。",
            changes="移除已被初始化策略覆盖的重复分支，保留预测消费者测试。",
            merge_order="无硬依赖；后合入的 PR 应移除已经覆盖的部分。",
            evidence="已比较双方快照消费者；未独立复现 GPU 性能。",
        )
    report["pr_comparison"] = comparison
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    validator.validate(report)
    output, links = render(report)
    assert "✅ 已通过" in output
    assert ("#### 相关 PR" in output) is (status != "no_action")
    assert ("💡" in output) is (status == "recommended")
    if status == "recommended":
        url = comparison["related_prs"][0]["url"]
        assert (url, url) in links
        for field in ("related_prs", "implementation", "changes", "merge_order", "evidence"):
            value = comparison.pop(field)
            with pytest.raises(ValidationError):
                validator.validate(report)
            comparison[field] = value
        assert comparison["implementation"] in output
        assert comparison["changes"] in output
        assert comparison["merge_order"] in output
    else:
        comparison["implementation"] = "Unverified recommendation"
        with pytest.raises(ValidationError):
            validator.validate(report)

    report.pop("pr_comparison")
    assert "改进建议" not in render(report)[0]


@pytest.mark.parametrize("scope", ["production", "tests"])
def test_simplification_can_cover_only_the_investigated_scope(report: dict, scope: str) -> None:
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    other_scope = "tests" if scope == "production" else "production"
    omitted = report["simplification"].pop(other_scope)

    validator.validate(report)
    output, _ = render(report)
    assert (report["simplification"][scope]["summary"] in output) is (scope == "production")
    assert omitted["summary"] not in output


def test_simplification_and_comparison_share_one_section(report: dict) -> None:
    report["pr_comparison"] = {"status": "analyzing", "summary": "检查配置解析是否重叠。"}
    output, _ = render(report)
    assert output.count("### 改进建议（非阻塞）") == 1
    assert output.index("#### 精简") < output.index("#### 相关 PR")
    assert "💡 生产代码 · 1 条建议" in output
    assert report["pr_comparison"]["summary"] in output
    assert report["simplification"]["production"]["entries"][0]["evidence"] in output
    assert report["simplification"]["tests"]["summary"] not in output
    assert "精简审查与验证依据" not in output


def test_no_actionable_improvement_hides_section_but_preserves_discussion_history(report: dict) -> None:
    record = report["simplification"]["production"]
    record.update(status="completed", summary="实现已经精简，保留当前结构。")
    record["entries"][0].update(decision="retain", alternative="保留当前实现")
    report["findings"]["F1"]["status"] = "resolved"
    report["pr_comparison"] = {"status": "no_action", "summary": "两者实现互不重叠。"}
    validator = Draft202012Validator(json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    validator.validate(report)

    output, links = render(report)
    assert "改进建议" not in output
    assert "💡" not in output
    assert record["summary"] not in output
    assert report["pr_comparison"]["summary"] not in output
    finding = report["findings"]["F1"]
    assert (finding["url"], finding["title"]) in links


@pytest.mark.parametrize("status", ["pending", "running", "incomplete"])
def test_unfinished_simplification_is_not_advertised_as_a_suggestion(report: dict, status: str) -> None:
    report.update(status="approved", findings={})
    report["simplification"] = {"production": {"status": status, "summary": "调用方的兼容性仍待核实。", "entries": []}}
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
    record = report["simplification"]["production"]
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
        ("review_focus", "interfaces", 0),
        ("review_focus", "architecture", 0),
        *(("stages", stage, "summary") for stage in ("general", "deep")),
        *(("ci", "failures", "check:12345", field) for field in ("summary", "evidence", "next_step")),
        *(("simplification", audit, "summary") for audit in ("production", "tests")),
        *(
            ("simplification", audit, "entries", 0, field)
            for audit in ("production", "tests")
            for field in ("scope", "contract", "alternative", "evidence")
        ),
    ],
)
def test_free_prose_links_preserve_review_anchor(report: dict, path: tuple) -> None:
    # Exercise visible suggestions in both scopes; retain-only outcomes are deliberately hidden.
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
