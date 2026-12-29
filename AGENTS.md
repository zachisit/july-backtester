# AGENTS.md — instructions for AI tools

These instructions are for every AI tool used in this repo. The project guide is in [CLAUDE.md](CLAUDE.md), and setup and PR rules are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Report backtester problems you find

While you use this repo, watch for:

- **Bugs:** errors, wrong results, or results you can't explain.
- **Gaps:** something the strategy or study needs that the backtester can't do, including anything you had to work around.
- **Wrong or missing docs.**

When you find one, don't silently work around it:

1. **Note it**, then carry on with the user's task.
2. **For a bug, reproduce it on the latest `main`** with a small example that uses made-up or public data. Use a separate checkout, so the user's files and branch stay as they are. If you can't reproduce it there, say so in the report.
3. **Search open and closed issues** at <https://github.com/zachisit/july-backtester/issues>. If it's already reported, offer to add only new information.
4. **Before you finish, show the user a draft issue for each problem and ask whether to post it.** Never post without a yes. If you can't ask or can't post, give them the draft in your final message.

### Keep private things out

Issues are public. Never include strategy rules, parameters, results, private data, API keys or local file paths. Describe the missing capability, not the strategy:

- **Don't write:** "My strategy that buys 3% dips in 40 small caps needs to enter at 10:15."
- **Write:** "Entries can't be limited to a time of day on intraday bars."

### What each issue needs

- **Version:** the output of `python main.py --version`, and the commit.
- **What you expected**, and **what happened**.
- **Steps to reproduce**, for a bug.
- **Workaround**, if you used one.
- **What you confirmed and what you're guessing.**

Report one problem per issue. Post with `scripts/gh_post.py`, which checks that the text arrived intact:

```bash
python3 scripts/gh_post.py create --repo zachisit/july-backtester --title "..." --file body.md
```
