# Issue tracker: GitHub

本仓库的 issues 与 PRD 都是 GitHub issue，统一用 `gh` CLI 操作。

## 约定

- 创建：`gh issue create --title "..." --body "..."`（多行 body 用 heredoc）
- 查看：`gh issue view <number> --comments`，需要时用 `jq` 过滤评论并读取 labels
- 列表：`gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'`，配合 `--label` / `--state` 过滤
- 评论：`gh issue comment <number> --body "..."`
- 加标签 / 去标签：`gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- 关闭：`gh issue close <number> --comment "..."`

在 clone 目录内运行 `gh` 会自动从 `git remote -v` 推断仓库。

## skill 说“publish to the issue tracker”

创建一个 GitHub issue。

## skill 说“fetch the relevant ticket”

运行 `gh issue view <number> --comments`。

## 本仓约束

只有用户明确要求时才 commit / push（见 `AGENTS.md` 第 8 节）；创建或修改 issue 属于外部写操作，按用户当次指示执行。
