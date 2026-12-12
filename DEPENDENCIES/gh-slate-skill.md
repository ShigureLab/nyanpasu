# gh-slate skill

Required by the current reviewer instructions. It describes the dashboard inspection, preview, revision-aware update, and verification workflow.

## Prerequisites and installation

Install [gh-slate](gh-slate.md) and authenticated [gh](github-cli.md), then install or update the skill in each reviewer's skill home. The [v0.1.3 skill](https://github.com/ShigureLab/gh-slate/blob/v0.1.3/skills/gh-slate/SKILL.md) covers field selection, compact previews, byte limits and separate checks for visible edits and rendering changes.

```bash
npx skills add https://github.com/ShigureLab/gh-slate --skill gh-slate
```

This method needs [Node.js/npm](nodejs.md). Use the service account's user/global skill scope; see [skill management](skill-management.md).

The [upstream skill installation guide](https://github.com/ShigureLab/gh-slate#install-the-agent-skill-separately) also documents installation through versions of `gh` that support `gh skill`. The CLI, skill, and Nyanpasu's bundled dashboard profile are distinct components.
