# Contributing to GateKeeper

GateKeeper signs people in for every OpenAgri service and decides what each account may do there, so changes
are kept small, tested and easy to review.

## Where

Open issues and pull requests at `openagri-eu/OpenAgri-GateKeeper`, against `main`. Work from there is passed on
to the long-term copy at `agstack/OpenAgri-GateKeeper` through pull requests.

Please report security problems privately as described in [SECURITY.md](SECURITY.md), never in a public issue.
Everyone taking part is expected to follow the [code of conduct](CODE_OF_CONDUCT.md).

## Setting up

You need Python 3.12.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.sample .env    # then fill in at least DJANGO_SECRET_KEY and JWT_SIGNING_KEY
```

The README explains the settings and how to run GateKeeper locally.

## Before you open a pull request

GitHub runs these checks on every push and pull request (`.github/workflows/tests.yml`); run them first:

```bash
pip install ruff==0.15.6
ruff check .
DATABASE_URL=sqlite:////tmp/gk_test.sqlite3 python manage.py makemigrations --check --dry-run
DATABASE_URL=sqlite:////tmp/gk_test.sqlite3 python manage.py test aegis
```

- Add or change tests with the behaviour you change, in `aegis/tests*.py`.
- A model change needs its migration, made with `python manage.py makemigrations` and committed with it.
- Keep settings in the environment (`gatekeeper/settings.py` reads them); document a new one in `.env.sample`
  and the README.
- Write commit messages as one short line that says what changes and why.

## Licence

GateKeeper is licensed under the Apache License 2.0. By contributing you agree that your contribution is
licensed under the same terms.
