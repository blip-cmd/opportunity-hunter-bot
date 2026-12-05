# Contributing

Thanks for helping. This repo holds only code. Profiles, configs, trackers and logs
live in a private data repo, so a pull request here never needs (or may contain)
anyone's personal data.

## Ground rules

- Follow the "Rules for this public repo" section of the README. A pull request that
  adds `pull_request_target`, prints hunt output or echoes a secret will be closed.
- No personal data in code, tests, comments or commit messages: no names, emails,
  profile text or Notion IDs. Put examples in clearly fake form (`example.org`).
- Change dependencies only by regenerating `requirements.lock` with
  `pip-compile --generate-hashes` on Python 3.13, and say why in the PR.
- Pin any new GitHub Action by commit SHA with the version as a comment.
- The bot never deletes anything in Notion. Keep it that way: writes go to "Bot:"
  columns, empty fields, Bot Finds and the activity log only.
- No em dashes in text the bot writes to Notion or email.

## Getting started

```bash
git clone https://github.com/<you>/opportunity-hunter-bot.git
cd opportunity-hunter-bot
python3.13 -m venv .venv && source .venv/bin/activate
pip install --require-hashes --no-deps -r requirements.lock
```

The hunters expect to run from a data folder that holds your own config
(`search/profile.md`, `search/scholarships/config.yaml` and so on). Copy the
package folders into that data folder and always start with a dry run:

```bash
python -m scholarhunt.run --dry-run --no-llm
python -m scholarhunt.run --promote-only --dry-run
python -m jobhunt.run --dry-run --no-llm
```

`--dry-run` sends no email and writes nothing to the tracker, state or Notion.

## How the shared Notion board fits in

1. Humans or agents drop raw links in **Inbox**.
2. Scholar Hunt adds its best weekly feed results to **Bot Finds**.
3. A person reviews each find and sets its feedback. Liked and rejected finds are fed
   back into the next run's scoring prompt.
4. Finds marked **Promote** are copied into the main tables with status Inbox, or
   marked Duplicate if they already exist there. This runs in the weekly hunt and in
   the Scholar Promote Sync workflow every other day.
5. Someone verifies the promoted row against the official page before relying on it.

## Making a change

1. Open an issue first for anything bigger than a small fix, so we agree on the approach.
2. Branch from `main`: `feat/...`, `fix/...` or `docs/...`.
3. Keep commits small with conventional messages (`feat(scholarhunt): ...`).
4. Run the dry runs above and paste the counts (not the titles) in the PR description.
5. Open the PR against `main`. Ryan reviews and merges.

## Good first contributions

The README's "What I would improve next" list is the backlog: unit tests for the
filters, deduplication and key rotation; a CI job that runs them without secrets;
and an example config so others can try the bot without the private repo.
