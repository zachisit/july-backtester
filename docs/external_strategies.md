# Loading strategies from outside this repo

Strategies in `custom_strategies/` are part of this repository. To keep your own
strategies out of it, store them in a separate folder and have the backtester
load them alongside the bundled ones. That folder can be a separate git
repository of your own. Two ways are supported, and you can use both.

## 1. `custom_strategies/private/`

This folder is gitignored, so nothing in it is ever committed here. If it
exists, every `*.py` file directly inside it is loaded. Files whose names
start with `_` are skipped.

```bash
mkdir -p custom_strategies/private
cp custom_strategies/sma_crossovers.py custom_strategies/private/my_strategy.py
```

To version the folder, clone a repository of your own into it:

```bash
git clone <your-strategies-repo-url> custom_strategies/private
```

## 2. `STRATEGY_PATHS`

Use this to load any other folders. Set `STRATEGY_PATHS` in `.env` (see
`.env.example`) or in the environment. Separate the folders with `:` on
macOS/Linux or `;` on Windows. Relative paths resolve against the repo root.

```env
STRATEGY_PATHS=custom_strategies/team_strategies:~/code/my-strategies
```

A value set in the environment overrides `.env`. A listed folder that does not
exist is logged and skipped.

## Rules

- **Strategy names share one namespace.** The bundled strategies and every
  extra folder register into the same registry, so names must be unique
  across all of them.
- **Folder names must be unique.** A module's import name comes from its
  folder name, for example `private.my_strategy`. A second folder with a name
  that is already in use is skipped with a warning; rename one of them.
- **Import errors don't stop a run.** A file in an extra folder that fails to
  import is logged and skipped. A bundled strategy that fails to import still
  aborts the run.
- **Check what loaded** with `python main.py --dry-run`.

Strategy files in an extra folder are written exactly like the bundled ones:
see [Writing Strategies](../README.md#writing-strategies) in the README.
