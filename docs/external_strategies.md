# Loading strategies from outside this repo

Strategies in `custom_strategies/` are part of this repository. To keep your own
strategies out of it, put them in a separate folder, usually a git repository of
your own, and the backtester loads them alongside the bundled ones. This repo
never records which folders or repositories you use.

There are two ways to do this, and you can use both.

## 1. A `custom_strategies/private*` folder

Every folder directly under `custom_strategies/` whose name starts with lowercase
`private` is loaded: `private`, `private2`, `private_bonds`, and so on. All of
them are gitignored, so nothing in them is ever committed here. Inside each one,
every `*.py` file is loaded, except files whose names start with `_`.

```bash
git clone <your-strategies-repo-url> custom_strategies/private
git clone <another-repo-url> custom_strategies/private_bonds
```

Name the folder yourself when you clone. Folder names may use only letters,
digits and underscores, because each folder is imported as a Python package.
Left to itself, `git clone` names the folder after the repository, and repository
names often contain hyphens.

A clone is an ordinary repository: commit and push from inside it.

```bash
cd custom_strategies/private
git add my_strategy.py
git commit -m "Add my strategy"
git push
```

### Keeping several clones up to date

List your clones in `private_repos.local` at the repo root. That file is
gitignored too. Write one `folder url [branch]` per line:

```text
# folder        url                                        [branch]
private         git@github.com:you/your-strategies.git
private_bonds   git@github.com:you/another-repo.git        main
```

Then clone the missing ones and pull the rest:

```bash
python scripts/private_repos.py          # clone missing repos, pull the rest
python scripts/private_repos.py --list   # show what is configured
```

The script won't pull a clone that is checked out on a different branch from
the one listed, or whose HEAD is detached. It tells you the command that fixes
it instead.

Save the file as UTF-8. In Windows PowerShell 5.1, `>` and `Out-File` write
UTF-16, which the script rejects. `Set-Content` works:

```powershell
Set-Content private_repos.local "private git@github.com:you/your-strategies.git"
```

## 2. `STRATEGY_PATHS`

Use this for folders that live anywhere else. Set `STRATEGY_PATHS` in `.env`
(see `.env.example`) or in the environment. Separate folders with `:` on
macOS/Linux or `;` on Windows. Relative paths resolve against the repo root. A
value set in the environment overrides `.env`.

```env
STRATEGY_PATHS=~/code/my_strategies:../research_strategies
```

```bash
# macOS / Linux, this terminal only
export STRATEGY_PATHS=~/code/my_strategies
```

```powershell
# Windows PowerShell, this terminal only
$env:STRATEGY_PATHS = "D:\code\my_strategies"
```

The same folder-name rule applies: letters, digits and underscores only.

## Rules

- **Strategy names share one namespace.** The bundled strategies and every
  extra folder register into the same registry, so strategy names must be
  unique across all of them.
- **Some folders are skipped, with a warning:**
  - a folder whose name isn't a valid Python identifier;
  - a second folder with a name already in use;
  - the same folder reached twice (for example through a symlink);
  - a folder named like an importable package (`helpers`, `json`, ...).
- **Capitalisation matters.** A folder named `Private...` is not loaded and
  logs a warning. On a case-insensitive filesystem it is still gitignored.
- **Import errors don't stop a run.** A file in an extra folder that fails to
  import is logged and skipped. A bundled strategy that fails to import still
  aborts the run.
- **Check what loaded** with `python main.py --dry-run`. It prints the number of
  strategies, not their names.

## A strategy committed to the public repo by mistake

Don't use `git mv` into a `private*` folder. It keeps the file tracked in this
repository under the new, ignored path, and `git status` then shows nothing
wrong. Move the file with your shell instead:

```bash
mv custom_strategies/my_strategy.py custom_strategies/private/   # PowerShell: Move-Item
cd custom_strategies/private
git add my_strategy.py
git commit -m "Move strategy to private"
git push
cd ../..
git add custom_strategies/
git commit -m "Remove strategy from public folder"
```

The mistaken commit stays in the public branch's history. If you already
pushed it, stop and tell the repository's maintainers.

## Moving from the old submodule

`custom_strategies/private` used to be a git submodule. After you pull this
change, an existing checkout there keeps working: git warns
`unable to rmdir 'custom_strategies/private': Directory not empty`, which is
expected, and leaves the folder in place. Don't run `git submodule deinit`. In a
fresh clone, use `git clone <url> custom_strategies/private` instead of
`git submodule update`.

Removing references from the current files doesn't change history: older
commits of this repository still contain the old submodule entry.
