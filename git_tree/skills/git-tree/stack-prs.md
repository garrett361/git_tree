# Open a stack of PRs for a git-tree branch chain

"Stack PRs", "stacked PRs", and "open a stack" all mean GitHub's native stacked pull requests, linked with `gh stack link` (step 5). Setting each PR's base to its parent branch is necessary but does not make a stack.

git-tree owns the branches; this only wires them up on GitHub. Every step is ordered so `gh` never creates a branch, never pushes one, and never writes local tracking state.

## Prerequisites

The branches already exist as a git-tree chain and have the shape you want. Independent mergeability is **not** checked here: a branch can be green at its own tip and still break its base once merged alone (ask for that review separately if it matters).

Run from any worktree of the repository; every command below names its branch explicitly, so which branch is checked out does not matter.

```sh
gh auth status
gh extension install github/gh-stack   # needs gh >= 2.90.0; the repo scope is enough
```

## 1. Read the chain

```sh
git tree --json
```

Each branch's `parent` field is its PR base. Order the branches bottom-up, root-most first, and name that order to the user before touching anything. Every step below runs in that order.

## 2. Preview and push the chain first

`git tree push <bottom-branch>` pushes `<bottom-branch>` and **every** descendant of it (including unrelated sibling branches in that subtree) to the tree's single remote with `--force-with-lease`, parents first. It can also exit 0 while skipping stale branches and their descendants in `skipped`.

Before asking for push approval, run a dry run using the exact branch name from JSON:

```sh
git tree --json push <bottom-branch> --dry-run
```

Compare `branches` and `skipped` against the intended chain:

- If `skipped` lists any branch in the chain (`reason` equal to `stale` or `ancestor_not_pushed`), propagate first (see `continue.md`).
- After propagating skipped branches, or after any other change that could alter the push set, repeat `git tree --json push <bottom-branch> --dry-run` so the preview reflects the updated subtree (propagation can make previously skipped sibling branches pushable too).
- Show the resulting full `branches` set to the user, calling out any unrelated sibling branches outside the intended chain, and get explicit push approval for that exact set.

Only after explicit user approval for the final previewed push set, run the push:

```sh
git tree --json push <bottom-branch> -y
```

After the real push, compare its `branches` and `skipped` against the intended chain and stop if any intended branch was omitted before creating any PR. Pushing before any `gh` call ensures `gh` never writes remote refs.

If the push fails with `error.kind` equal to `lease_rejected` (exit 4), stop before creating PRs. Fetch and inspect every branch in the push, and reconcile remote commits by rebasing or merging before pushing again (fetching advances the lease, so a blind retry can overwrite those commits).

## 3. Propose every title and body, then wait

Draft, for each branch bottom-up:

- a **title**, defaulting to that branch's headline commit subject in conventional-commit form
- a **body** summarizing why the branch exists, what changed in that branch alone, and how it was verified; never mention the stack, the parent PR, or a position in it (GitHub's stack UI shows all of that, and the text would drift whenever the stack changes)

Show them all to the user together and take accept-or-revise feedback per PR **before** creating anything. A body is public the moment its PR exists, and editing it later leaves the first version in the PR's edit history.

## 4. Create the PRs bottom-up

```sh
gh pr create --draft --base <parent> --head <branch> --title <title> --body-file <file>
```

Go bottom-up so PR numbers increase up the stack, matching the order a reviewer reads them in. `--draft` is the default; drop it only when asked. Do not assume drafts skip CI, which depends entirely on the repository's workflow triggers.

## 5. Link the stack, by number

```sh
gh stack link --base <bottom-parent> <n1> <n2> <n3>
```

`--base` is the bottom PR's base, its git-tree parent. Without it, `gh stack link` rebases the bottom PR onto the repository's default branch.

Pass **PR numbers, never branch names**. Numeric arguments resolving to existing PRs make this a pure association write: no push, no PR creation, and no change to the titles and bodies just agreed. Branch-name arguments are pushed and turned into fresh PRs with generated titles and bodies instead.

Use no other `gh stack` subcommand: `init`, `add`, `rebase`, `sync`, and `submit` write `.git/gh-stack` and assume ownership of branches and rebases, which is git-tree's. Omit `--open` to keep drafts.

## 6. Verify

```sh
gh api graphql -f query='{ repository(owner:"<owner>", name:"<repo>") {
  pullRequest(number: <n>) { stack { number size } stackEntry { position } baseRefName } } }'
```

`stack` must be non-null with `size` equal to the chain length, and every PR's `baseRefName` must be its git-tree parent. Report the stack number and the PR numbers in order.

## Ordering constraints

- Creating PRs before pushing: `gh pr create` fails on a branch the remote does not have, and letting `gh stack link` push instead hands remote-ref writes to a tool git-tree knows nothing of.
- Linking by branch name: silently creates duplicate PRs carrying generated descriptions.

## After the stack exists

- `git tree propagate <branch>` followed by a force-push of every branch does **not** break the stack. Its number, size, positions, and bases all survive a full rewrite, so nothing needs re-linking.
- `gh stack link <stack-number> <n>` appends PR `<n>` to an existing stack. A numeric first argument matching a stack is read as that stack, so its current members need not be re-listed.
- There is no per-PR unlink. To drop one PR from a stack, run `gh stack unstack <stack-number>` (an association-only write on GitHub, the one other `gh stack` subcommand this procedure uses) and re-`link` the remaining PRs by number; the re-link gets a new stack number.
- Once a PR merges, re-home the remaining branches (see `land.md`).
- GitHub's limits: same-repo branches only, linear history between layers (git-tree's cascade guarantees that), and 100 PRs per stack.
